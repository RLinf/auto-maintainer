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

"""Task mainlines (strategic roadmaps), Feishu document references, and
plan-vs-reality reconciliation.

Everything here is strictly internal (never reaches ``PublicText``). Repositories
store their approved roadmap in the memory repo at ``roadmap/mainlines.yaml``.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .clock import utc_now
from .pr_taxonomy import CATEGORY_COLORS, CategoryColor, PrClassification, slugify
from .records import PersonAlias
from .scoring import StageGoal
from .snapshot import IssueSnapshot, Mergeable, PrSnapshot, PrState

MAINLINES_SCHEMA = 1

FEISHU_APP_ID = "FEISHU_APP_ID"
FEISHU_APP_SECRET = "FEISHU_APP_SECRET"
FEISHU_WEBHOOK_URL = "FEISHU_WEBHOOK_URL"
FEISHU_VERIFICATION_TOKEN = "FEISHU_VERIFICATION_TOKEN"
FEISHU_SECRETS: tuple[str, ...] = (
    FEISHU_APP_ID,
    FEISHU_APP_SECRET,
    FEISHU_WEBHOOK_URL,
    FEISHU_VERIFICATION_TOKEN,
)

FeishuSourceKind = Literal["docx", "wiki", "bitable", "sheet", "markdown"]
FeishuSignal = Literal["plan", "scrum", "assignment"]
FeishuSourceRole = Literal[
    "plan",
    "scrum",
    "assignment",
    "roadmap",
    "weekly",
    "task_table",
    "bitable",
    "spec",
]
MainlinePriority = Literal["P0", "P1", "P2"]
MainlineStatus = Literal["active", "planning", "completed", "paused"]
DeliverableStage = Literal[
    "gap", "planned", "in_progress", "in_review", "blocked", "done"
]
AlignmentKind = Literal["critical_path", "on_track", "off_track"]

_FEISHU_HOSTS = ("feishu.cn", "larksuite.com", "larkoffice.com")
_FEISHU_PATH_RE = re.compile(
    r"^/(?P<kind>docx|docs|wiki|base|sheets)/(?P<token>[A-Za-z0-9_-]{8,128})(?:/.*)?$"
)
_DOC_DONE_TOKENS = frozenset(
    {
        "done",
        "completed",
        "complete",
        "finished",
        "merged",
        "closed",
        "shipped",
        "已完成",
        "完成",
        "已合入",
        "已上线",
        "[x]",
    }
)
_DOC_IN_PROGRESS_TOKENS = frozenset(
    {
        "in_progress",
        "in progress",
        "doing",
        "wip",
        "active",
        "review",
        "in_review",
        "进行中",
        "开发中",
        "审阅中",
        "推进中",
    }
)
_PARENS_SUFFIX_RE = re.compile(r"\s*[\(（][^\)）]*[\)）]\s*$")


class FeishuDocRef(BaseModel):
    """Parsed reference to a Feishu/Lark Docx, Wiki node, or Bitable app."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    kind: FeishuSourceKind
    token: str
    table_id: str | None = None
    view_id: str | None = None
    url: str = ""


def parse_feishu_url(url: str) -> FeishuDocRef | None:
    """Parse a Feishu/Lark Docx, Wiki, or Bitable URL into a ``FeishuDocRef``.

    Returns ``None`` for non-http(s) URLs, URLs with embedded credentials, or
    unsupported hosts/paths.
    """
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if not parsed.netloc or "@" in parsed.netloc:
        return None
    host = (parsed.hostname or "").lower()
    if not any(host == h or host.endswith(f".{h}") for h in _FEISHU_HOSTS):
        return None
    m = _FEISHU_PATH_RE.match(parsed.path.rstrip("/"))
    if not m:
        return None
    raw_kind = m.group("kind")
    token = m.group("token")
    qs = parse_qs(parsed.query)
    table_id = (qs.get("table") or [None])[0]
    sheet_id = (qs.get("sheet") or [None])[0]
    view_id = (qs.get("view") or [None])[0]
    if raw_kind in ("docx", "docs"):
        kind: FeishuSourceKind = "docx"
    elif raw_kind == "wiki":
        kind = "wiki"
    elif raw_kind == "sheets":
        kind = "sheet"
        table_id = table_id or sheet_id
    else:
        kind = "bitable"
    return FeishuDocRef(
        kind=kind,
        token=token,
        table_id=table_id or None,
        view_id=view_id or None,
        url=raw,
    )


_ANY_HTTP_URL_RE = re.compile(r"https?://[^\s<>)\"'\]]+")


def extract_feishu_urls(text: str, *, limit: int = 5) -> list[FeishuDocRef]:
    """Extract distinct supported Feishu/Lark document URLs from free-form text."""
    out: list[FeishuDocRef] = []
    seen: set[tuple[str, str, str | None]] = set()
    for m in _ANY_HTTP_URL_RE.finditer(text or ""):
        candidate = m.group(0).rstrip(".,;:!?)。，；！？")
        ref = parse_feishu_url(candidate)
        if ref is None:
            continue
        sig = (ref.kind, ref.token, ref.table_id)
        if sig in seen:
            continue
        seen.add(sig)
        out.append(ref)
        if len(out) >= limit:
            break
    return out


_DOC_GH_PR_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)",
    re.IGNORECASE,
)
_DOC_AM_PR_RE = re.compile(
    r"/pr/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(\d+)\b",
    re.IGNORECASE,
)
_DOC_NUM_REF_RE = re.compile(r"(?<![A-Za-z0-9_./&#])(?:PR\s*)?#(\d+)\b", re.IGNORECASE)


def extract_doc_tracked_pr_numbers(
    docs: Sequence[FeishuFetchedDoc],
    *,
    repo: str,
    open_pr_numbers: Collection[int],
    roadmap: MainlineRoadmap | None = None,
) -> set[int]:
    """Return open PR numbers explicitly tracked in Scrum / assignment / planning docs.

    Intersects all extracted references with ``open_pr_numbers`` so dates, issue IDs,
    or unrelated numbers never pollute the tracked PR set.
    """
    open_set = {int(n) for n in open_pr_numbers}
    if not open_set:
        return set()
    repo_low = (repo or "").lower()
    tracked: set[int] = set()

    if roadmap is not None:
        for ml in roadmap.mainlines:
            if ml.status != "active":
                continue
            for d in ml.deliverables:
                for n in d.linked_prs:
                    if n in open_set:
                        tracked.add(n)

    for doc in docs:
        md = doc.markdown or ""
        if not md:
            continue
        for m in _DOC_GH_PR_RE.finditer(md):
            if m.group(1).lower() == repo_low:
                num = int(m.group(2))
                if num in open_set:
                    tracked.add(num)
        for m in _DOC_AM_PR_RE.finditer(md):
            if m.group(1).lower() == repo_low:
                num = int(m.group(2))
                if num in open_set:
                    tracked.add(num)
        for m in _DOC_NUM_REF_RE.finditer(md):
            num = int(m.group(1))
            if num in open_set:
                tracked.add(num)
    return tracked


def infer_feishu_signals(
    title: str, role: str = "roadmap", markdown: str = ""
) -> list[FeishuSignal]:
    """Infer which project signals (plan, scrum, assignment) a Feishu source carries."""
    hay = f"{title or ''} {markdown[:600] if markdown else ''}".lower()
    r = (role or "").lower()
    found: set[FeishuSignal] = set()

    if r in ("plan", "roadmap", "spec") or any(
        k in hay
        for k in (
            "plan",
            "roadmap",
            "version",
            "版本",
            "规划",
            "路线图",
            "milestone",
            "okr",
        )
    ):
        found.add("plan")
    if r in ("scrum", "weekly") or any(
        k in hay
        for k in (
            "scrum",
            "sprint",
            "进展",
            "周会",
            "迭代",
            "进度",
            "standup",
            "weekly",
        )
    ):
        found.add("scrum")
    if r in ("assignment", "bitable", "task_table") or any(
        k in hay
        for k in (
            "assign",
            "review",
            "分配",
            "分工",
            "排班",
            "审阅",
            "派单",
            "pr 分配",
        )
    ):
        found.add("assignment")

    if not found:
        return ["plan"]
    return [s for s in ("plan", "scrum", "assignment") if s in found]


def classify_feishu_error(message: str) -> str:
    """Classify a redacted Feishu API error string into an actionable onboarding hint code."""
    low = (message or "").lower()
    if any(
        k in low
        for k in (
            "10003",
            "10014",
            "auth failed",
            "not configured",
            "app_id",
            "app_secret",
        )
    ):
        return "auth"
    if any(k in low for k in ("99991672", "99991668", "scope", "access_denied")):
        return "app_scope"
    if any(
        k in low
        for k in (
            "1770032",
            "131006",
            "1254302",
            "91403",
            "99991663",
            "99991664",
            "403",
            "forbidden",
            "permission",
        )
    ):
        return "doc_collaborator"
    if any(k in low for k in ("1770002", "131005", "1254004", "404", "not found")):
        return "not_found"
    return "other"


class FeishuSourceConfig(BaseModel):
    """One Feishu/Lark planning document bound to a repository."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=1, max_length=500)
    kind: FeishuSourceKind = "docx"
    role: FeishuSourceRole = "roadmap"
    signals: list[FeishuSignal] = Field(default_factory=list)
    write_back: bool = False
    sync_block_id: str | None = None
    enabled: bool = True
    last_revision: str | None = None
    last_synced_at: datetime | None = None
    last_writeback_at: datetime | None = None

    @field_validator("id")
    @classmethod
    def _clean_id(cls, value: str) -> str:
        return slugify(value, fallback="source")

    def effective_signals(self) -> list[FeishuSignal]:
        if self.signals:
            return [
                s for s in ("plan", "scrum", "assignment") if s in set(self.signals)
            ]
        return infer_feishu_signals(self.title, self.role)


class FeishuFetchedDoc(BaseModel):
    """Normalized content read from a Feishu Docx, Wiki node, or Bitable."""

    model_config = ConfigDict(extra="ignore")

    source_id: str = ""
    title: str = ""
    kind: FeishuSourceKind = "docx"
    revision: str = ""
    markdown: str = ""
    records: list[dict[str, Any]] = Field(default_factory=list)
    fetched_at: datetime = Field(default_factory=utc_now)


class MainlineDeliverable(BaseModel):
    """One concrete deliverable / key milestone under a strategic mainline."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=600)
    owner: str | None = None
    """Resolved GitHub login, when matched."""
    owner_raw: str = ""
    """Original name from the planning document if not yet mapped to a login."""
    critical_path: bool = False
    due_date: str | None = None
    doc_status: str = ""
    """Status string reported by the Feishu document or Bitable record."""
    linked_prs: list[int] = Field(default_factory=list)
    linked_issues: list[int] = Field(default_factory=list)
    linked_topics: list[str] = Field(default_factory=list)
    pinned: bool = False
    """Pinned deliverables keep their title, owner, and critical_path across syncs."""

    @field_validator("id")
    @classmethod
    def _clean_id(cls, value: str) -> str:
        return slugify(value, fallback="deliverable")


class MainlineMilestone(BaseModel):
    """One dated milestone checkpoint along a mainline's timeline."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=160)
    date: str | None = None
    status: Literal["planned", "in_progress", "done", "at_risk"] = "planned"
    note: str = Field(default="", max_length=400)

    @field_validator("id")
    @classmethod
    def _clean_id(cls, value: str) -> str:
        return slugify(value, fallback="ms")


class MainlineProgressUpdate(BaseModel):
    """One timestamped progress log entry recorded on a mainline."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    date: str = Field(min_length=8, max_length=16)
    author: str = Field(default="", max_length=80)
    summary: str = Field(min_length=1, max_length=1000)
    status: MainlineStatus | None = None
    progress_pct: int | None = Field(default=None, ge=0, le=100)
    pr_numbers: list[int] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)


class Mainline(BaseModel):
    """One strategic workstream / initiative in a repository's roadmap."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=140)
    objective: str = Field(default="", max_length=800)
    priority: MainlinePriority = "P1"
    status: MainlineStatus = "active"
    owner: str | None = None
    milestone: str = ""
    start_date: str | None = None
    target_date: str | None = None
    progress_override: int | None = Field(default=None, ge=0, le=100)
    milestones: list[MainlineMilestone] = Field(default_factory=list, max_length=20)
    progress_updates: list[MainlineProgressUpdate] = Field(
        default_factory=list, max_length=60
    )
    color: CategoryColor = "blue"
    linked_categories: list[str] = Field(default_factory=list)
    linked_tracking_issues: list[int] = Field(default_factory=list)
    boost: float = Field(default=4.0, ge=0.0, le=10.0)
    deliverables: list[MainlineDeliverable] = Field(default_factory=list, max_length=60)
    source_id: str | None = None
    pinned: bool = False

    @field_validator("id")
    @classmethod
    def _clean_id(cls, value: str) -> str:
        return slugify(value, fallback="mainline")

    @field_validator("color", mode="before")
    @classmethod
    def _valid_color(cls, value: Any) -> CategoryColor:
        if isinstance(value, str) and value in CATEGORY_COLORS:
            return value  # type: ignore[return-value]
        return "blue"


class MainlineRoadmap(BaseModel):
    """A repository's approved mainline roadmap and Feishu planning sources."""

    model_config = ConfigDict(extra="ignore")

    version: int = MAINLINES_SCHEMA
    sources: list[FeishuSourceConfig] = Field(default_factory=list, max_length=20)
    mainlines: list[Mainline] = Field(default_factory=list, max_length=20)
    notes: str = Field(default="", max_length=2000)
    updated_at: datetime = Field(default_factory=utc_now)
    updated_by: str = "service"

    def mainline(self, mainline_id: str | None) -> Mainline | None:
        if not mainline_id:
            return None
        for ml in self.mainlines:
            if ml.id == mainline_id:
                return ml
        return None

    def find_deliverable(
        self, deliverable_id: str
    ) -> tuple[Mainline, MainlineDeliverable] | None:
        for ml in self.mainlines:
            for d in ml.deliverables:
                if d.id == deliverable_id:
                    return ml, d
        return None

    def source(self, source_id: str | None) -> FeishuSourceConfig | None:
        if not source_id:
            return None
        for src in self.sources:
            if src.id == source_id:
                return src
        return None


class PrMainlineMatch(BaseModel):
    """Alignment of one PR against the repository's active mainlines."""

    model_config = ConfigDict(extra="ignore")

    repo: str
    number: int
    mainline_id: str | None = None
    deliverable_id: str | None = None
    alignment: AlignmentKind = "off_track"
    rationale: str = Field(default="", max_length=500)
    overridden: bool = False
    override_by: str | None = None
    updated_at: datetime = Field(default_factory=utc_now)


class DeliverableProgress(BaseModel):
    """Live plan-vs-reality status for one deliverable."""

    model_config = ConfigDict(extra="ignore")

    deliverable_id: str
    mainline_id: str
    stage: DeliverableStage
    open_prs: list[int] = Field(default_factory=list)
    merged_prs: list[int] = Field(default_factory=list)
    failing_prs: list[int] = Field(default_factory=list)
    open_issues: list[int] = Field(default_factory=list)
    drift: str | None = None


class MainlineSummary(BaseModel):
    """Rollup metrics for one mainline (Home bar & Roadmap overview)."""

    model_config = ConfigDict(extra="ignore")

    id: str
    title: str
    priority: MainlinePriority
    status: MainlineStatus
    color: CategoryColor
    owner: str | None = None
    milestone: str = ""
    start_date: str | None = None
    target_date: str | None = None
    total_deliverables: int = 0
    done_deliverables: int = 0
    progress_pct: int = 0
    milestone_count: int = 0
    done_milestones: int = 0
    latest_update: MainlineProgressUpdate | None = None
    gap_count: int = 0
    blocker_count: int = 0
    drift_count: int = 0
    open_pr_count: int = 0
    needs_review_count: int = 0
    source_url: str | None = None


class FocusRatio(BaseModel):
    """How open PRs split between critical-path, on-track, and off-track work."""

    model_config = ConfigDict(extra="ignore")

    critical_path: int = 0
    critical_path_needs_review: int = 0
    on_track: int = 0
    on_track_needs_review: int = 0
    off_track: int = 0
    off_track_needs_review: int = 0
    total_open: int = 0


class MainlineReconciliation(BaseModel):
    """Complete plan-vs-reality reconciliation output for a repository."""

    model_config = ConfigDict(extra="ignore")

    summaries: list[MainlineSummary] = Field(default_factory=list)
    deliverable_progress: dict[str, DeliverableProgress] = Field(default_factory=dict)
    focus_ratio: FocusRatio = Field(default_factory=FocusRatio)


# ---- YAML serialization --------------------------------------------------------------


def parse_mainlines_yaml(text: str | None) -> MainlineRoadmap | None:
    """Parse ``roadmap/mainlines.yaml`` into a ``MainlineRoadmap``."""
    if not text or not text.strip():
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    try:
        return MainlineRoadmap.model_validate(data)
    except Exception:
        return None


def dump_mainlines_yaml(roadmap: MainlineRoadmap) -> str:
    """Serialize ``roadmap`` into clean, human-editable YAML."""
    payload = roadmap.model_dump(mode="json", exclude_none=True)
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


# ---- Person name normalization -------------------------------------------------------


def _norm_person_token(raw: str) -> str:
    cleaned = raw.strip().lstrip("@").strip()
    cleaned = _PARENS_SUFFIX_RE.sub("", cleaned).strip()
    return cleaned.lower()


def resolve_person_name(
    raw: str,
    aliases: Sequence[PersonAlias],
    known_logins: set[str] | frozenset[str] = frozenset(),
) -> str | None:
    """Resolve a Feishu display name or handle (e.g. ``@Alice (ext)``) to a GitHub login."""
    if not raw or not raw.strip():
        return None
    exact = raw.strip().lstrip("@").strip().lower()
    norm = _norm_person_token(raw)
    if not exact and not norm:
        return None

    login_by_low = {lg.lower(): lg for lg in known_logins}
    if exact in login_by_low:
        return login_by_low[exact]
    if norm in login_by_low:
        return login_by_low[norm]

    for a in aliases:
        if a.login.lower() in (exact, norm):
            return a.login
        alias_exact = a.alias.strip().lower()
        alias_norm = _norm_person_token(a.alias)
        if exact == alias_exact or norm == alias_norm:
            return a.login
    return None


# ---- StageGoal synthesis -------------------------------------------------------------


def mainlines_to_stage_goals(roadmap: MainlineRoadmap) -> list[StageGoal]:
    """Synthesize ``StageGoal`` entries from active mainlines for priority scoring."""
    goals: list[StageGoal] = []
    for ml in roadmap.mainlines:
        if ml.status != "active" or ml.boost <= 0:
            continue
        keywords: list[str] = []
        for token in [
            ml.id,
            ml.title,
            *ml.linked_categories,
            *(d.title for d in ml.deliverables[:12]),
        ]:
            t = token.strip()
            if t and t.lower() not in {k.lower() for k in keywords}:
                keywords.append(t)
        if not keywords:
            continue
        goals.append(
            StageGoal(
                id=f"mainline:{ml.id}",
                title=f"[{ml.priority}] {ml.title}",
                description=ml.objective,
                keywords=keywords,
                boost=ml.boost,
                active=True,
                added_by="mainline",
            )
        )
    return goals


# ---- Plan-vs-reality reconciliation --------------------------------------------------


def _doc_status_kind(doc_status: str) -> Literal["done", "in_progress", "other"]:
    low = (doc_status or "").strip().lower()
    if not low:
        return "other"
    if low in _DOC_DONE_TOKENS or any(
        tok in low for tok in ("已完成", "已合入", "已上线", "completed", "done")
    ):
        return "done"
    if low in _DOC_IN_PROGRESS_TOKENS or any(
        tok in low for tok in ("进行中", "开发中", "审阅中", "in progress", "wip")
    ):
        return "in_progress"
    return "other"


def reconcile_roadmap(
    roadmap: MainlineRoadmap,
    open_prs: Sequence[PrSnapshot],
    *,
    all_prs: Sequence[PrSnapshot] = (),
    open_issues: Sequence[IssueSnapshot] = (),
    classifications: Mapping[int, PrClassification] = {},
    alignments: Mapping[int, PrMainlineMatch] = {},
    needs_review_nums: set[int] | frozenset[int] = frozenset(),
    failing_ci_nums: set[int] | frozenset[int] = frozenset(),
) -> MainlineReconciliation:
    """Reconcile planned mainlines/deliverables against live GitHub PRs, issues, and CI."""
    open_pr_map = {p.number: p for p in open_prs}
    all_pr_map = {p.number: p for p in all_prs}
    all_pr_map.update(open_pr_map)
    open_issue_nums = {i.number for i in open_issues}

    # Map topic_id -> open PR numbers from classifications
    prs_by_topic: dict[str, set[int]] = {}
    for num, cls in classifications.items():
        if num in open_pr_map and cls.effective_topic:
            prs_by_topic.setdefault(cls.effective_topic, set()).add(num)

    # Map (mainline_id, deliverable_id) -> aligned open PR numbers
    aligned_by_deliv: dict[tuple[str, str], set[int]] = {}
    aligned_by_mainline: dict[str, set[int]] = {}
    for num, match in alignments.items():
        if num not in open_pr_map or not match.mainline_id:
            continue
        aligned_by_mainline.setdefault(match.mainline_id, set()).add(num)
        if match.deliverable_id:
            aligned_by_deliv.setdefault(
                (match.mainline_id, match.deliverable_id), set()
            ).add(num)

    # Also derive implicit mainline membership from explicit deliverable links
    explicit_pr_mainline: dict[int, tuple[str, str, bool]] = {}
    for ml in roadmap.mainlines:
        for d in ml.deliverables:
            for pr_num in d.linked_prs:
                if pr_num in open_pr_map:
                    explicit_pr_mainline.setdefault(
                        pr_num, (ml.id, d.id, d.critical_path or ml.priority == "P0")
                    )
            for tid in d.linked_topics:
                for pr_num in prs_by_topic.get(tid, ()):
                    explicit_pr_mainline.setdefault(
                        pr_num, (ml.id, d.id, d.critical_path or ml.priority == "P0")
                    )

    deliverable_progress: dict[str, DeliverableProgress] = {}
    summaries: list[MainlineSummary] = []

    for ml in roadmap.mainlines:
        ml_open_prs: set[int] = set(aligned_by_mainline.get(ml.id, ()))
        done_count = 0
        gap_count = 0
        blocker_count = 0
        drift_count = 0

        for d in ml.deliverables:
            # Collect all PRs connected to this deliverable
            candidate_prs: set[int] = set(d.linked_prs)
            candidate_prs.update(aligned_by_deliv.get((ml.id, d.id), ()))
            for tid in d.linked_topics:
                candidate_prs.update(prs_by_topic.get(tid, ()))

            d_open: list[int] = []
            d_merged: list[int] = []
            d_failing: list[int] = []
            for num in sorted(candidate_prs):
                snap = all_pr_map.get(num)
                if num in open_pr_map:
                    d_open.append(num)
                    ml_open_prs.add(num)
                    if num in failing_ci_nums:
                        d_failing.append(num)
                elif snap is not None and snap.state == PrState.MERGED:
                    d_merged.append(num)

            d_open_issues = sorted(
                num for num in d.linked_issues if num in open_issue_nums
            )
            doc_kind = _doc_status_kind(d.doc_status)
            drift: str | None = None

            # Determine live stage
            if d_open:
                non_draft_open = [n for n in d_open if not open_pr_map[n].is_draft]
                if any(n in needs_review_nums for n in d_open):
                    stage: DeliverableStage = "in_review"
                elif non_draft_open and all(
                    n in failing_ci_nums
                    or open_pr_map[n].mergeable == Mergeable.CONFLICTING
                    for n in non_draft_open
                ):
                    stage = "blocked"
                else:
                    stage = "in_progress"
                if doc_kind == "done":
                    drift = f"Feishu marked done, but PR #{d_open[0]} is still open"
            elif d_merged:
                stage = "done"
                if doc_kind == "in_progress":
                    drift = f"PR #{d_merged[0]} already merged; Feishu doc can be marked done"
            elif d_open_issues:
                stage = "planned"
                if doc_kind == "done":
                    drift = f"Feishu marked done, but issue #{d_open_issues[0]} is still open"
            elif doc_kind == "done":
                stage = "done"
            else:
                stage = "gap"
                if doc_kind == "in_progress":
                    drift = "Marked in progress in Feishu, but no PR or issue linked on GitHub"

            if stage == "done":
                done_count += 1
            elif stage == "gap":
                gap_count += 1
            if stage == "blocked" or (d.critical_path and stage in ("gap", "blocked")):
                blocker_count += 1
            if drift:
                drift_count += 1

            deliverable_progress[d.id] = DeliverableProgress(
                deliverable_id=d.id,
                mainline_id=ml.id,
                stage=stage,
                open_prs=d_open,
                merged_prs=d_merged,
                failing_prs=d_failing,
                open_issues=d_open_issues,
                drift=drift,
            )

        # Also include open PRs whose category is linked to this mainline
        if ml.linked_categories:
            linked_cats = set(ml.linked_categories)
            for pr in open_prs:
                cls = classifications.get(pr.number)
                if cls and cls.effective_category in linked_cats:
                    ml_open_prs.add(pr.number)

        total_d = len(ml.deliverables)
        computed_pct = (
            round((done_count / total_d) * 100)
            if total_d
            else (100 if ml.status == "completed" else 0)
        )
        pct = ml.progress_override if ml.progress_override is not None else computed_pct
        done_ms = sum(1 for ms in ml.milestones if ms.status == "done")
        latest_upd = (
            max(
                ml.progress_updates,
                key=lambda u: (u.date, u.created_at.isoformat()),
            )
            if ml.progress_updates
            else None
        )
        src = roadmap.source(ml.source_id)
        summaries.append(
            MainlineSummary(
                id=ml.id,
                title=ml.title,
                priority=ml.priority,
                status=ml.status,
                color=ml.color,
                owner=ml.owner,
                milestone=ml.milestone,
                start_date=ml.start_date,
                target_date=ml.target_date,
                total_deliverables=total_d,
                done_deliverables=done_count,
                progress_pct=pct,
                milestone_count=len(ml.milestones),
                done_milestones=done_ms,
                latest_update=latest_upd,
                gap_count=gap_count,
                blocker_count=blocker_count,
                drift_count=drift_count,
                open_pr_count=len(ml_open_prs),
                needs_review_count=sum(
                    1 for n in ml_open_prs if n in needs_review_nums
                ),
                source_url=src.url if src else None,
            )
        )

    # Compute Focus Ratio across all open PRs
    crit = crit_rev = on_t = on_t_rev = off_t = off_t_rev = 0
    active_ids = {ml.id for ml in roadmap.mainlines if ml.status == "active"}
    active_cat_map: dict[str, Mainline] = {}
    for ml in roadmap.mainlines:
        if ml.status == "active":
            for cid in ml.linked_categories:
                active_cat_map.setdefault(cid, ml)

    for pr in open_prs:
        nr = pr.number in needs_review_nums
        match = alignments.get(pr.number)
        kind: AlignmentKind = "off_track"
        if match and match.mainline_id in active_ids:
            kind = match.alignment
        elif pr.number in explicit_pr_mainline:
            ml_id, _, is_crit = explicit_pr_mainline[pr.number]
            if ml_id in active_ids:
                kind = "critical_path" if is_crit else "on_track"
        else:
            cls = classifications.get(pr.number)
            if cls and cls.effective_category in active_cat_map:
                kind = "on_track"

        if kind == "critical_path":
            crit += 1
            if nr:
                crit_rev += 1
        elif kind == "on_track":
            on_t += 1
            if nr:
                on_t_rev += 1
        else:
            off_t += 1
            if nr:
                off_t_rev += 1

    return MainlineReconciliation(
        summaries=summaries,
        deliverable_progress=deliverable_progress,
        focus_ratio=FocusRatio(
            critical_path=crit,
            critical_path_needs_review=crit_rev,
            on_track=on_t,
            on_track_needs_review=on_t_rev,
            off_track=off_t,
            off_track_needs_review=off_t_rev,
            total_open=len(open_prs),
        ),
    )


_STAGE_ZH: dict[str, str] = {
    "done": "✅ 已合入",
    "in_review": "🔍 评审中",
    "in_progress": "🛠 进行中",
    "blocked": "🔴 CI阻塞",
    "planned": "📋 已规划(有Issue)",
    "gap": "⚪ 未启动缺口",
}

_STAGE_EN: dict[str, str] = {
    "done": "✅ Merged",
    "in_review": "🔍 In review",
    "in_progress": "🛠 In progress",
    "blocked": "🔴 CI blocked",
    "planned": "📋 Planned (Issue)",
    "gap": "⚪ Gap",
}


def render_feishu_doc_feedback(
    repo: str,
    *,
    signals: Sequence[str],
    summaries: Sequence[MainlineSummary],
    roadmap: MainlineRoadmap | None,
    deliverable_progress: Mapping[str, DeliverableProgress],
    gaps: Sequence[Mapping[str, Any]] = (),
    drifts: Sequence[Mapping[str, Any]] = (),
    blockers: Sequence[Mapping[str, Any]] = (),
    unstaffed_prs: Sequence[Mapping[str, Any]] = (),
    workloads: Sequence[Mapping[str, Any]] = (),
    emergent_tasks: Sequence[Mapping[str, Any]] = (),
    updated_at_iso: str = "",
    language: str = "zh",
) -> tuple[str, list[dict[str, str]]]:
    """Render live GitHub progress feedback tailored to a Feishu document's signals.

    Returns ``(markdown_block_text, structured_rows)`` for Docx, Bitable, and Sheets write-back.
    """
    zh = language.lower().startswith("zh")
    stage_map = _STAGE_ZH if zh else _STAGE_EN
    sigs = set(signals) or {"plan"}
    ts = updated_at_iso[:19].replace("T", " ") if updated_at_iso else ""
    lines: list[str] = [
        f"更新时间: {ts} UTC · 仓库: {repo}"
        if zh
        else f"Updated: {ts} UTC · Repo: {repo}"
    ]
    rows: list[dict[str, str]] = []

    if "plan" in sigs:
        active = [s for s in summaries if s.status != "paused"]
        total_d = sum(s.total_deliverables for s in active)
        done_d = sum(s.done_deliverables for s in active)
        lines.append(
            f"\n【版本规划进展】已完成 {done_d}/{total_d} 项交付"
            if zh
            else f"\n[Version Plan Progress] {done_d}/{total_d} deliverables completed"
        )
        for s in active[:8]:
            if zh:
                gap_txt = f" · 未启动 {s.gap_count}" if s.gap_count else ""
                blk_txt = f" · 阻塞 {s.blocker_count}" if s.blocker_count else ""
                lines.append(
                    f"• [{s.priority}] {s.title}: {s.done_deliverables}/{s.total_deliverables} ({s.progress_pct}%) · 开放 PR {s.open_pr_count}{gap_txt}{blk_txt}"
                )
            else:
                gap_txt = f" · {s.gap_count} gaps" if s.gap_count else ""
                blk_txt = f" · {s.blocker_count} blocked" if s.blocker_count else ""
                lines.append(
                    f"• [{s.priority}] {s.title}: {s.done_deliverables}/{s.total_deliverables} ({s.progress_pct}%) · {s.open_pr_count} open PRs{gap_txt}{blk_txt}"
                )
        if roadmap:
            for ml in roadmap.mainlines:
                for d in ml.deliverables:
                    prog = deliverable_progress.get(d.id)
                    stage = prog.stage if prog else "gap"
                    prs = (
                        ", ".join(f"#{n}" for n in (prog.open_prs + prog.merged_prs))
                        if prog
                        else ""
                    )
                    rows.append(
                        {
                            "模块": f"[{ml.priority}] {ml.title}",
                            "任务/PR": d.title + (f" ({prs})" if prs else ""),
                            "负责人/审阅人": f"@{d.owner}"
                            if d.owner
                            else (d.owner_raw or "-"),
                            "文档状态": d.doc_status or "-",
                            "GitHub实况": stage_map.get(stage, stage),
                            "联动建议": (prog.drift if prog and prog.drift else ""),
                            "更新时间": ts,
                        }
                    )
        if gaps:
            lines.append(
                ("未启动缺口: " if zh else "Unstarted gaps: ")
                + ("、".join if zh else ", ".join)(
                    str(g.get("deliverable_title") or "") for g in gaps[:6]
                )
            )

    if "scrum" in sigs:
        lines.append("\n【Scrum 实时进展对账】")
        ready_close = [d for d in drifts if d.get("stage") == "done"]
        if ready_close:
            lines.append(
                "✅ 代码已合入（可在文档结项）: "
                + "、".join(
                    f"{d.get('deliverable_title')} ({', '.join('#' + str(n) for n in d.get('merged_prs', []))})"
                    for d in ready_close[:6]
                )
            )
        if blockers:
            lines.append(
                "🔴 阻塞/CI失败: "
                + "、".join(
                    f"{b.get('deliverable_title')} ({', '.join('#' + str(n) for n in b.get('failing_prs', []))})"
                    for b in blockers[:6]
                )
            )
        other_drifts = [d for d in drifts if d.get("stage") != "done"]
        if other_drifts:
            lines.append(
                "⚠️ 文档状态偏差: "
                + "；".join(
                    f"{d.get('deliverable_title')}: {d.get('drift')}"
                    for d in other_drifts[:5]
                )
            )
        if emergent_tasks:
            lines.append(
                "🆕 计划外活跃任务簇: "
                + "、".join(
                    f"{et.get('title')} ({', '.join('#' + str(n) for n in et.get('pr_numbers', [])[:4])})"
                    for et in emergent_tasks[:5]
                )
            )
            for et in emergent_tasks[:10]:
                rows.append(
                    {
                        "模块": str(et.get("category_label") or "计划外任务"),
                        "任务/PR": f"{et.get('title')} ({', '.join('#' + str(n) for n in et.get('pr_numbers', []))})",
                        "负责人/审阅人": "-",
                        "文档状态": "未在文档中",
                        "GitHub实况": f"活跃 PR {len(et.get('pr_numbers', []))} 个",
                        "联动建议": "建议评估是否纳入版本计划",
                        "更新时间": ts,
                    }
                )
        if not ready_close and not blockers and not other_drifts:
            lines.append("当前 Scrum 状态与 GitHub 代码实况一致，无阻塞项。")

    if "assignment" in sigs:
        lines.append(f"\n【PR 分配与评审负载】待分配 PR: {len(unstaffed_prs)} 个")
        for p in unstaffed_prs[:10]:
            sugs = p.get("suggestions") or []
            rec = f" → 建议 @{sugs[0]['login']}" if sugs else ""
            lines.append(
                f"• PR #{p.get('number')} {str(p.get('title') or '')[:60]} (等待 {int(p.get('waiting_hours') or 0)}h){rec}"
            )
            rows.append(
                {
                    "模块": str(
                        (p.get("mainline") or {}).get("mainline_title")
                        or p.get("category_label")
                        or "待分配PR"
                    ),
                    "任务/PR": f"PR #{p.get('number')} {p.get('title')}",
                    "负责人/审阅人": f"建议 @{sugs[0]['login']}" if sugs else "待指派",
                    "文档状态": "待分配",
                    "GitHub实况": f"等待 {int(p.get('waiting_hours') or 0)}h",
                    "联动建议": sugs[0].get("reason", "") if sugs else "",
                    "更新时间": ts,
                }
            )
        if workloads:
            load_parts = [
                f"@{w.get('login')}({w.get('active_reviews')}/{w.get('weekly_review_cap')}审)"
                for w in workloads[:10]
            ]
            lines.append("成员负载: " + " · ".join(load_parts))

    if not rows:
        rows.append(
            {
                "模块": repo,
                "任务/PR": "全部同步完成",
                "负责人/审阅人": "-",
                "文档状态": "-",
                "GitHub实况": "正常",
                "联动建议": "",
                "更新时间": ts,
            }
        )

    return "\n".join(lines).strip(), rows
