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

"""PR classification taxonomy, task topics, and deterministic grouping signals.

Everything here is internal to the dashboard and maintainers. Repositories define
their own category taxonomy (stored in the memory repo as
``knowledge/pr_taxonomy.yaml``) or let an agent discover one from open PRs.
"""

from __future__ import annotations

import fnmatch
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .clock import utc_now
from .issue_tasks import extract_pr_refs, parse_tracking_issue
from .snapshot import IssueSnapshot, LinkedPr, PrSnapshot

TAXONOMY_SCHEMA = 1

CategoryColor = Literal[
    "blue",
    "green",
    "purple",
    "amber",
    "rose",
    "teal",
    "indigo",
    "slate",
]

CATEGORY_COLORS: tuple[CategoryColor, ...] = (
    "blue",
    "green",
    "purple",
    "amber",
    "rose",
    "teal",
    "indigo",
    "slate",
)

Confidence = Literal["high", "medium", "low"]
ClassifiedBy = Literal["heuristic", "agent", "human"]
TopicSource = Literal["issue", "stack", "agent", "human"]
TopicStatus = Literal["active", "archived"]

DETACHED_TOPIC = ""
"""Sentinel stored in ``topic_override`` when a person explicitly removes a PR from
its assigned topic without assigning a new one."""

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(value: str, *, fallback: str = "item", max_len: int = 48) -> str:
    """Normalize a label or title into a stable lowercase slug."""
    s = _SLUG_RE.sub("_", value.strip().lower()).strip("_")
    if len(s) > max_len:
        s = s[:max_len].rstrip("_")
    return s or fallback


class PrCategoryDef(BaseModel):
    """One category in a repository's PR taxonomy."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=600)
    """Inclusion and exclusion rules for the classifying agent."""
    paths: list[str] = Field(default_factory=list, max_length=40)
    """Glob hints matched against changed file paths."""
    keywords: list[str] = Field(default_factory=list, max_length=40)
    """Keyword hints matched against PR title or summary."""
    color: CategoryColor = "blue"
    default_reviewers: list[str] = Field(default_factory=list, max_length=20)
    """Suggested domain reviewers for one-click assignment."""
    github_label: str | None = Field(default=None, max_length=80)
    """Optional repository label to propose when syncing labels."""

    @field_validator("id")
    @classmethod
    def _clean_id(cls, value: str) -> str:
        cleaned = slugify(value, fallback="")
        if not cleaned:
            raise ValueError(f"invalid category id: {value!r}")
        return cleaned

    @field_validator("color", mode="before")
    @classmethod
    def _valid_color(cls, value: Any) -> CategoryColor:
        if isinstance(value, str) and value in CATEGORY_COLORS:
            return value  # type: ignore[return-value]
        return "blue"


class PrTaxonomy(BaseModel):
    """A repository's controlled PR classification taxonomy."""

    model_config = ConfigDict(extra="ignore")

    version: int = TAXONOMY_SCHEMA
    categories: list[PrCategoryDef] = Field(default_factory=list, max_length=24)
    fallback_id: str = "other"
    fallback_label: str = "Other"
    grouping_notes: str = Field(default="", max_length=2000)
    """Repository-wide classification boundary rules (e.g., primary intent vs module)."""
    updated_at: datetime = Field(default_factory=utc_now)
    updated_by: str = "service"

    def category(self, cat_id: str | None) -> PrCategoryDef | None:
        if not cat_id:
            return None
        for cat in self.categories:
            if cat.id == cat_id:
                return cat
        return None

    def valid_ids(self) -> set[str]:
        return {c.id for c in self.categories} | {self.fallback_id}

    def label_for(self, cat_id: str | None) -> str:
        if not cat_id:
            return self.fallback_label
        cat = self.category(cat_id)
        if cat is not None:
            return cat.label
        if cat_id == self.fallback_id:
            return self.fallback_label
        return cat_id

    def color_for(self, cat_id: str | None) -> CategoryColor:
        cat = self.category(cat_id)
        return cat.color if cat is not None else "slate"

    def order(self) -> list[str]:
        ids = [c.id for c in self.categories]
        if self.fallback_id not in ids:
            ids.append(self.fallback_id)
        return ids


class PrTopic(BaseModel):
    """A concrete task / initiative cluster grouping related PRs in a repository."""

    model_config = ConfigDict(extra="ignore")

    repo: str
    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(default="", max_length=600)
    category_id: str | None = None
    issue_number: int | None = None
    status: TopicStatus = "active"
    source: TopicSource = "agent"
    overlap_warning: str | None = Field(default=None, max_length=400)
    """Set when multiple PRs in this topic appear duplicate or heavily overlapping."""
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("id")
    @classmethod
    def _clean_id(cls, value: str) -> str:
        return slugify(value, fallback="topic")


class PrClassification(BaseModel):
    """Internal classification record for a single pull request."""

    model_config = ConfigDict(extra="ignore")

    repo: str
    number: int
    category_id: str = "other"
    secondary_categories: list[str] = Field(default_factory=list, max_length=3)
    topic_id: str | None = None
    confidence: Confidence = "medium"
    rationale: str = Field(default="", max_length=500)
    classified_sha: str | None = None
    classified_title: str = ""
    classified_dirs: list[str] = Field(default_factory=list)
    classified_by: ClassifiedBy = "heuristic"
    category_override: str | None = None
    topic_override: str | None = None
    override_by: str | None = None
    override_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utc_now)

    @property
    def effective_category(self) -> str:
        return self.category_override or self.category_id

    @property
    def effective_topic(self) -> str | None:
        if self.topic_override is not None:
            return self.topic_override or None
        return self.topic_id

    @property
    def overridden(self) -> bool:
        return self.category_override is not None or self.topic_override is not None


class ClassificationCorrection(BaseModel):
    """A human category override kept as a few-shot lesson for future classifications."""

    model_config = ConfigDict(extra="ignore")

    number: int
    title: str
    top_paths: list[str] = Field(default_factory=list)
    from_category: str
    to_category: str
    by: str
    at: datetime = Field(default_factory=utc_now)


class TaxonomySuggestion(BaseModel):
    """Agent suggestion for a missing category when many PRs fall into fallback."""

    model_config = ConfigDict(extra="ignore")

    id: str
    label: str
    description: str = ""
    sample_prs: list[int] = Field(default_factory=list)


class DeterministicSignals(BaseModel):
    """Zero-cost deterministic relationships extracted from PR metadata & issues."""

    model_config = ConfigDict(extra="ignore")

    stacked_pairs: list[tuple[int, int]] = Field(default_factory=list)
    """(child_pr, parent_pr) where child.base_ref == parent.head_ref."""
    pr_references: dict[int, list[int]] = Field(default_factory=dict)
    """PR number -> other open PR numbers referenced with dependency/follow-up wording."""
    issue_links: dict[int, list[int]] = Field(default_factory=dict)
    """Issue number -> open PR numbers linked to it (body refs or tracking issue)."""
    issue_titles: dict[int, str] = Field(default_factory=dict)
    """Issue number -> title (and section hint when from a tracking issue)."""
    pr_tracking_section: dict[int, str] = Field(default_factory=dict)
    """PR number -> section heading in a tracking issue, when linked to one."""
    file_overlaps: dict[int, list[tuple[int, float, list[str]]]] = Field(
        default_factory=dict
    )
    """PR number -> list of (other_pr, jaccard_score, shared_paths) above threshold."""


# ---- YAML serialization --------------------------------------------------------------


def parse_taxonomy_yaml(text: str | None) -> PrTaxonomy | None:
    """Parse ``knowledge/pr_taxonomy.yaml`` into a ``PrTaxonomy``."""
    if not text or not text.strip():
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    try:
        return PrTaxonomy.model_validate(data)
    except Exception:
        return None


def dump_taxonomy_yaml(taxonomy: PrTaxonomy) -> str:
    """Serialize ``taxonomy`` into clean human-editable YAML."""
    payload = taxonomy.model_dump(mode="json", exclude_none=True)
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


# ---- Path summarization & material-change checks -------------------------------------


def top_directories(pr: PrSnapshot, *, depth: int = 3, limit: int = 8) -> list[str]:
    """Compact directory prefixes touched by ``pr`` (e.g. ``src/envs/sim``)."""
    counts: Counter[str] = Counter()
    for f in pr.files:
        parts = [p for p in f.path.strip("/").split("/") if p]
        if not parts:
            continue
        if len(parts) == 1:
            key = parts[0]
        else:
            key = "/".join(parts[: min(depth, len(parts) - 1)])
        counts[key] += 1
    return [d for d, _ in counts.most_common(limit)]


def summarize_paths(pr: PrSnapshot, *, depth: int = 3, limit: int = 8) -> list[str]:
    """Human- and agent-friendly directory summary of ``pr.files``."""
    by_dir: dict[str, list[int]] = {}
    for f in pr.files:
        parts = [p for p in f.path.strip("/").split("/") if p]
        if not parts:
            continue
        key = (
            parts[0]
            if len(parts) == 1
            else "/".join(parts[: min(depth, len(parts) - 1)]) + "/"
        )
        agg = by_dir.setdefault(key, [0, 0, 0])
        agg[0] += 1
        agg[1] += f.additions
        agg[2] += f.deletions
    ranked = sorted(
        by_dir.items(), key=lambda kv: (-kv[1][0], -(kv[1][1] + kv[1][2]), kv[0])
    )
    out = [f"{d} ({n}f, +{a}/-{r})" for d, (n, a, r) in ranked[:limit]]
    if len(ranked) > limit:
        out.append(f"... (+{len(ranked) - limit} dirs)")
    return out


def needs_reclassification(
    pr: PrSnapshot, existing: PrClassification | None, taxonomy: PrTaxonomy
) -> bool:
    """Whether ``pr`` needs agent classification or re-classification."""
    if existing is None:
        return True
    if existing.overridden:
        return False
    if existing.classified_by == "heuristic":
        return True
    if existing.category_id not in taxonomy.valid_ids():
        return True
    if existing.classified_title and existing.classified_title != pr.title:
        return True
    if existing.classified_dirs:
        now_dirs = set(top_directories(pr, depth=2, limit=6))
        old_dirs = set(existing.classified_dirs)
        if now_dirs and old_dirs and not (now_dirs & old_dirs):
            return True
    return False


# ---- Heuristic pre-classification ----------------------------------------------------


def heuristic_classify(
    pr: PrSnapshot,
    taxonomy: PrTaxonomy,
    *,
    summary: str = "",
    tracking_section: str = "",
) -> PrClassification | None:
    """Fast rule-based category match from ``taxonomy`` path globs and keywords.

    Returns ``None`` when no category has a clear deterministic signal.
    """
    if not taxonomy.categories:
        return None
    title_low = pr.title.lower()
    text_low = " ".join(
        [pr.title, summary, tracking_section, " ".join(pr.labels)]
    ).lower()
    paths = pr.paths

    scored: list[tuple[float, PrCategoryDef, str]] = []
    for cat in taxonomy.categories:
        score = 0.0
        reasons: list[str] = []
        if cat.paths and paths:
            matched_paths = [
                p for p in paths if any(fnmatch.fnmatch(p, g) for g in cat.paths)
            ]
            if matched_paths:
                ratio = len(matched_paths) / max(1, len(paths))
                score += 2.0 + 3.0 * ratio
                reasons.append(f"{len(matched_paths)}/{len(paths)} paths")
        if cat.keywords:
            kw_hits = [
                kw
                for kw in cat.keywords
                if kw.strip()
                and (
                    re.search(rf"(?<![\w-]){re.escape(kw.lower())}(?![\w-])", text_low)
                    if kw.isascii()
                    else kw.lower() in text_low
                )
            ]
            if kw_hits:
                title_hit = any(kw.lower() in title_low for kw in kw_hits)
                score += (2.5 if title_hit else 1.5) + 0.5 * min(len(kw_hits), 3)
                reasons.append(f"keywords: {', '.join(kw_hits[:3])}")
        if cat.github_label and any(
            lbl.lower() == cat.github_label.lower() for lbl in pr.labels
        ):
            score += 3.0
            reasons.append(f"label: {cat.github_label}")
        if score >= 2.5:
            scored.append((score, cat, "; ".join(reasons)))

    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    top_score, top_cat, top_reason = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else 0.0
    confidence: Confidence = (
        "high"
        if top_score >= 4.5 and top_score - second_score >= 1.5
        else "medium"
        if top_score >= 3.0
        else "low"
    )
    secondary = [
        cat.id for s, cat, _ in scored[1:3] if s >= 2.5 and cat.id != top_cat.id
    ]
    return PrClassification(
        repo=pr.repo,
        number=pr.number,
        category_id=top_cat.id,
        secondary_categories=secondary,
        confidence=confidence,
        rationale=f"Matched {top_reason}",
        classified_sha=pr.head_sha,
        classified_title=pr.title,
        classified_dirs=top_directories(pr, depth=2, limit=6),
        classified_by="heuristic",
    )


# ---- Deterministic relationship & overlap signals ------------------------------------

_ISSUE_REF_RE = re.compile(
    r"\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?|part\s+of|relat(?:ed|es)\s+to|for|track(?:s|ed\s+in)?)\s+#(\d+)\b",
    re.I,
)
_PR_DEP_RE = re.compile(
    r"\b(?:depend(?:s|ing)?\s+on|based\s+on|follow[- ]?up\s+(?:to|of|on)|supersedes?|replaces?|builds?\s+on|stacked\s+on|after)\s+#(\d+)\b",
    re.I,
)
_BOILERPLATE_FILES = frozenset(
    {
        "readme.md",
        "changelog.md",
        "pyproject.toml",
        "uv.lock",
        "package.json",
        "package-lock.json",
        "requirements.txt",
        "setup.py",
        "setup.cfg",
        "__init__.py",
    }
)


def _is_nontrivial_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    return name not in _BOILERPLATE_FILES


def detect_path_overlap(
    prs: Sequence[PrSnapshot],
    *,
    min_shared: int = 2,
    min_jaccard: float = 0.25,
) -> dict[int, list[tuple[int, float, list[str]]]]:
    """Find pairs of open PRs modifying heavily overlapping non-boilerplate files."""
    by_pr: dict[int, set[str]] = {}
    for pr in prs:
        paths = {p for p in pr.paths if _is_nontrivial_path(p)}
        if paths:
            by_pr[pr.number] = paths
    overlaps: dict[int, list[tuple[int, float, list[str]]]] = defaultdict(list)
    numbers = sorted(by_pr)
    for i, a in enumerate(numbers):
        pa = by_pr[a]
        for b in numbers[i + 1 :]:
            pb = by_pr[b]
            shared = sorted(pa & pb)
            if not shared:
                continue
            union = len(pa | pb)
            jaccard = len(shared) / union if union else 0.0
            # Trigger on >= min_shared shared files, or single-file exact overlap
            # when both PRs touch <= 2 files and jaccard >= 0.5.
            if (len(shared) >= min_shared and jaccard >= min_jaccard) or (
                len(shared) == 1 and len(pa) <= 2 and len(pb) <= 2 and jaccard >= 0.5
            ):
                overlaps[a].append((b, round(jaccard, 2), shared[:5]))
                overlaps[b].append((a, round(jaccard, 2), shared[:5]))
    for num in overlaps:
        overlaps[num].sort(key=lambda x: (-x[1], x[0]))
    return dict(overlaps)


def extract_deterministic_signals(
    prs: Sequence[PrSnapshot],
    issues: Sequence[IssueSnapshot] = (),
) -> DeterministicSignals:
    """Extract stacked PRs, PR dependency references, issue links, and file overlaps."""
    open_nums = {pr.number for pr in prs}
    by_head: dict[str, list[int]] = defaultdict(list)
    for pr in prs:
        if pr.head_ref and pr.head_ref != pr.base_ref:
            by_head[pr.head_ref].append(pr.number)

    stacked_pairs: list[tuple[int, int]] = []
    for pr in prs:
        if pr.base_ref and pr.base_ref in by_head:
            for parent in by_head[pr.base_ref]:
                if parent != pr.number:
                    stacked_pairs.append((pr.number, parent))

    pr_refs: dict[int, list[int]] = {}
    issue_links: dict[int, set[int]] = defaultdict(set)
    issue_titles: dict[int, str] = {i.number: i.title for i in issues}
    pr_tracking_section: dict[int, str] = {}

    # 1. Inspect PR bodies for dependency PR refs and issue links
    for pr in prs:
        text = f"{pr.title}\n{pr.body or ''}"
        deps = sorted(
            {
                int(m.group(1))
                for m in _PR_DEP_RE.finditer(text)
                if int(m.group(1)) in open_nums and int(m.group(1)) != pr.number
            }
        )
        if deps:
            pr_refs[pr.number] = deps
        for m in _ISSUE_REF_RE.finditer(text):
            ref = int(m.group(1))
            if ref != pr.number and ref not in open_nums:
                issue_links[ref].add(pr.number)

    # 2. Inspect stored issues (especially tracking issues) for linked PRs & sections
    extra_prs = [LinkedPr(repo=p.repo, number=p.number, title=p.title) for p in prs]
    for issue in issues:
        for linked in issue.linked_prs:
            if linked.repo == issue.repo and linked.number in open_nums:
                issue_links[issue.number].add(linked.number)
        board = parse_tracking_issue(issue, extra_prs=extra_prs)
        if board and board.tasks:
            for task in board.tasks:
                refs = [
                    r.number
                    for r in task.linked_prs
                    if r.repo == issue.repo and r.number in open_nums
                ]
                for ref_repo, ref_num in extract_pr_refs(
                    task.raw_line, issue.repo, issue_number=issue.number
                ):
                    if (
                        ref_repo == issue.repo
                        and ref_num in open_nums
                        and ref_num not in refs
                    ):
                        refs.append(ref_num)
                for num in refs:
                    issue_links[issue.number].add(num)
                    if task.section:
                        pr_tracking_section[num] = task.section

    overlaps = detect_path_overlap(prs)
    return DeterministicSignals(
        stacked_pairs=stacked_pairs,
        pr_references=pr_refs,
        issue_links={k: sorted(v) for k, v in issue_links.items() if v},
        issue_titles=issue_titles,
        pr_tracking_section=pr_tracking_section,
        file_overlaps=overlaps,
    )
