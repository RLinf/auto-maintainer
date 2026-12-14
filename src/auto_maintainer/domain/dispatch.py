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

"""Pure domain rules for the Repository Task Dispatch Center:
- Issue assignees & per-member dispatch capacity / OOO / Feishu open_id
- Ball-in-court classification & SLA radar alerts
- Team workload calculation & load-aware assignee recommendations
- Personal "My Desk" priority buckets
- Feishu Interactive Card builders (digest, SLA alerts, assignment notices)

No I/O; imports only sibling ``domain`` modules.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .clock import utc_now
from .governance import Governance
from .issues import IssueEvaluation
from .mainlines import (
    FocusRatio,
    MainlineReconciliation,
    MainlineRoadmap,
    MainlineSummary,
    PrMainlineMatch,
)
from .pr_taxonomy import PrClassification, PrTaxonomy
from .records import PersonAlias, PrAssignee
from .review import ReviewState
from .run_ci import has_failing_ci
from .scoring import Evaluation
from .snapshot import IssueSnapshot, Mergeable, PrSnapshot

IssueRole = Literal["owner", "triager"]
BallInCourt = Literal["triage", "reviewer", "author", "ci", "merge"]
MemberLoadStatus = Literal["available", "busy", "overloaded", "ooo", "excluded"]
SlaAlertKind = Literal[
    "unstaffed_pr",
    "review_overdue",
    "ci_blocked_critical",
    "unowned_p0_issue",
]


class IssueAssignee(BaseModel):
    """A person owning or triaging an issue in the service."""

    model_config = ConfigDict(extra="ignore")

    repo: str
    number: int
    login: str
    role: IssueRole = "owner"
    kind: Literal["claimed", "assigned"] = "assigned"
    by: str = ""
    at: datetime = Field(default_factory=utc_now)


class MemberDispatchProfile(BaseModel):
    """Per-repository capacity, OOO status, focus areas, and optional Feishu open_id."""

    model_config = ConfigDict(extra="ignore")

    repo: str
    login: str
    weekly_review_cap: int = Field(default=6, ge=0, le=50)
    weekly_owner_cap: int = Field(default=4, ge=0, le=50)
    ooo_until: str | None = None
    ooo_note: str = Field(default="", max_length=200)
    focus_areas: list[str] = Field(default_factory=list, max_length=20)
    feishu_open_id: str = Field(default="", max_length=120)
    exclude_from_review: bool = False
    exclude_reason: str = Field(default="", max_length=120)
    updated_by: str = ""
    updated_at: datetime = Field(default_factory=utc_now)


class PrCourtStatus(BaseModel):
    """Where the ball currently sits for one open PR and whether it breached SLA."""

    model_config = ConfigDict(extra="ignore")

    number: int
    court: BallInCourt
    waiting_hours: float = 0.0
    sla_hours: float = 72.0
    overdue: bool = False
    holders: list[str] = Field(default_factory=list)


class MemberWorkload(BaseModel):
    """Live workload & availability rollup for one team member."""

    model_config = ConfigDict(extra="ignore")

    login: str
    alias: str = ""
    role: str = ""
    areas: list[str] = Field(default_factory=list)
    focus_areas: list[str] = Field(default_factory=list)
    feishu_open_id: str = ""
    ooo_until: str | None = None
    ooo_note: str = ""
    is_ooo: bool = False
    exclude_from_review: bool = False
    exclude_reason: str = ""
    weekly_review_cap: int = 6
    weekly_owner_cap: int = 4
    active_reviews: int = 0
    waiting_on_me_reviews: int = 0
    owned_prs: int = 0
    owned_issues: int = 0
    load_ratio: float = 0.0
    status: MemberLoadStatus = "available"


class AssigneeSuggestion(BaseModel):
    """One ranked assignee candidate with load-aware score and explanation."""

    model_config = ConfigDict(extra="ignore")

    login: str
    alias: str = ""
    score: float
    reason: str
    load_status: MemberLoadStatus = "available"
    active_reviews: int = 0
    weekly_review_cap: int = 6


class SlaAlert(BaseModel):
    """Actionable SLA breach or bottleneck surfaced on the Radar tab."""

    model_config = ConfigDict(extra="ignore")

    kind: SlaAlertKind
    severity: Literal["critical", "warn"]
    repo: str
    number: int | None = None
    item_type: Literal["pr", "issue"] = "pr"
    title: str
    mainline_title: str | None = None
    ball_in_court: str
    waiting_hours: float
    sla_hours: float
    holders: list[str] = Field(default_factory=list)
    recommended_assignee: str | None = None
    summary: str


class MyDeskPrItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    number: int
    title: str
    url: str
    court: BallInCourt
    waiting_hours: float
    overdue: bool = False
    tier: str | None = None
    mainline_title: str | None = None
    critical_path: bool = False
    reason: str = ""


class MyDeskTaskItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["deliverable", "issue"]
    id: str
    number: int | None = None
    title: str
    subtitle: str = ""
    stage: str = ""
    tier: str | None = None
    critical_path: bool = False


class MyDeskView(BaseModel):
    """Personal action buckets for the signed-in user."""

    model_config = ConfigDict(extra="ignore")

    login: str
    is_ooo: bool = False
    ooo_until: str | None = None
    blocking_others: list[MyDeskPrItem] = Field(default_factory=list)
    my_prs_need_action: list[MyDeskPrItem] = Field(default_factory=list)
    ready_to_land: list[MyDeskPrItem] = Field(default_factory=list)
    my_tasks: list[MyDeskTaskItem] = Field(default_factory=list)


# ---- Pure computation rules ----------------------------------------------------------


def _sla_hours(tier: str | None, critical_path: bool) -> float:
    if critical_path or tier == "P0":
        return 16.0
    if tier == "P1":
        return 36.0
    return 72.0


def compute_pr_court(
    pr: PrSnapshot,
    review_state: ReviewState,
    assignees: Sequence[PrAssignee],
    *,
    tier: str | None = None,
    critical_path: bool = False,
    ci_failed: bool | None = None,
    now: datetime | None = None,
) -> PrCourtStatus:
    """Determine where the ball sits for one open PR and whether it breached SLA."""
    now = now or utc_now()
    ref_time = pr.updated_at or pr.created_at or now
    waiting_hours = round(max(0.0, (now - ref_time).total_seconds() / 3600.0), 1)
    sla = _sla_hours(tier, critical_path)
    failing = has_failing_ci(pr) if ci_failed is None else ci_failed
    owners = [a.login for a in assignees if a.role == "owner"]
    reviewers = [a.login for a in assignees if a.role == "reviewer"]

    changes_requested = bool(pr.reviews and pr.reviews[-1].state == "CHANGES_REQUESTED")
    if (
        pr.is_draft
        or review_state == ReviewState.DRAFT
        or (review_state == ReviewState.UP_TO_DATE and changes_requested)
    ):
        court: BallInCourt = "author"
        holders = [pr.author]
    elif review_state != ReviewState.UP_TO_DATE:
        if not assignees:
            court = "triage"
            holders = []
        else:
            court = "reviewer"
            holders = reviewers or owners
    elif pr.mergeable == Mergeable.CONFLICTING:
        court = "author"
        holders = [pr.author]
    elif failing:
        court = "ci"
        holders = [pr.author]
    else:
        court = "merge"
        holders = owners or reviewers or [pr.author]

    overdue = court in ("triage", "reviewer", "ci") and waiting_hours >= sla
    return PrCourtStatus(
        number=pr.number,
        court=court,
        waiting_hours=waiting_hours,
        sla_hours=sla,
        overdue=overdue,
        holders=holders,
    )


_BOT_LOGINS = frozenset(
    {
        "github-actions",
        "dependabot",
        "renovate",
        "codecov",
        "pre-commit-ci",
        "copilot",
        "copilot-pull-request-reviewer",
        "copilot-swe-agent",
        "github-copilot",
        "coderabbitai",
        "gemini-code-assist",
        "sourcery-ai",
        "mergify",
        "kodiak-hq",
    }
)


def is_bot_login(login: str) -> bool:
    """Whether ``login`` looks like an automated bot account unsuitable for PR review."""
    low = (login or "").strip().lower()
    if not low:
        return True
    if low in _BOT_LOGINS:
        return True
    return low.endswith("[bot]") or low.endswith("-bot") or low.endswith("_bot")


def _module_prefixes(path: str) -> list[tuple[str, float]]:
    """Extract normalized module prefixes from a file path with specificity weights."""
    parts = [p for p in path.strip().strip("/").split("/") if p]
    if len(parts) <= 1:
        return []
    dirs = parts[:-1]
    out: list[tuple[str, float]] = []
    if len(dirs) >= 3:
        out.append(("/".join(dirs[:3]).lower(), 1.0))
    if len(dirs) >= 2:
        out.append(("/".join(dirs[:2]).lower(), 0.7))
    out.append((dirs[0].lower(), 0.35))
    return out


class ModuleAffinityIndex:
    """Precomputed historical contribution and review affinity per user and module."""

    def __init__(self) -> None:
        # login_low -> {module_prefix -> weighted_score}
        self.contrib_score: dict[str, dict[str, float]] = {}
        self.contrib_prs: dict[str, dict[str, int]] = {}
        self.review_score: dict[str, dict[str, float]] = {}
        self.review_prs: dict[str, dict[str, int]] = {}
        self.category_reviews: dict[str, dict[str, int]] = {}
        self.active_logins: dict[str, str] = {}


def compute_module_affinities(
    all_prs: Sequence[PrSnapshot],
    *,
    pr_assignees: Sequence[PrAssignee] = (),
    classifications: Mapping[int, PrClassification] | None = None,
    now: datetime | None = None,
) -> ModuleAffinityIndex:
    """Build module contribution & review affinity index from cached PR snapshots."""
    now = now or utc_now()
    idx = ModuleAffinityIndex()
    cls_map = classifications or {}
    assignees_by_pr: dict[int, list[PrAssignee]] = {}
    for a in pr_assignees:
        assignees_by_pr.setdefault(a.number, []).append(a)

    for pr in all_prs:
        # Collect unique modules touched by this PR with max specificity weight per module
        pr_mods: dict[str, float] = {}
        for f in pr.files:
            for mod, w in _module_prefixes(f.path):
                if w > pr_mods.get(mod, 0.0):
                    pr_mods[mod] = w

        ref_t = pr.updated_at or pr.created_at or now
        age_days = max(0.0, (now - ref_t).total_seconds() / 86400.0)
        recency = 1.5 if age_days <= 90.0 else (1.0 if age_days <= 240.0 else 0.6)
        state_str = str(pr.state.value if hasattr(pr.state, "value") else pr.state)
        merged_w = 1.8 if state_str.upper() == "MERGED" else 1.0

        author_low = pr.author.lower()
        if pr.author and not is_bot_login(pr.author):
            idx.active_logins.setdefault(author_low, pr.author)
            c_scores = idx.contrib_score.setdefault(author_low, {})
            c_counts = idx.contrib_prs.setdefault(author_low, {})
            for mod, mw in pr_mods.items():
                c_scores[mod] = c_scores.get(mod, 0.0) + mw * recency * merged_w
                c_counts[mod] = c_counts.get(mod, 0) + 1

        # Distinct human reviewers from actual PR reviews and recorded assignees
        reviewers: dict[str, str] = {}
        for rev in pr.reviews:
            if rev.author and not is_bot_login(rev.author):
                rlow = rev.author.lower()
                if rlow != author_low:
                    reviewers[rlow] = rev.author
        for a in assignees_by_pr.get(pr.number, ()):
            if a.login and not is_bot_login(a.login):
                rlow = a.login.lower()
                if rlow != author_low:
                    reviewers.setdefault(rlow, a.login)

        cls = cls_map.get(pr.number)
        cat_id = cls.effective_category if cls is not None else None
        for rlow, disp in reviewers.items():
            idx.active_logins.setdefault(rlow, disp)
            r_scores = idx.review_score.setdefault(rlow, {})
            r_counts = idx.review_prs.setdefault(rlow, {})
            for mod, mw in pr_mods.items():
                r_scores[mod] = r_scores.get(mod, 0.0) + mw * recency
                r_counts[mod] = r_counts.get(mod, 0) + 1
            if cat_id:
                rc = idx.category_reviews.setdefault(rlow, {})
                rc[cat_id] = rc.get(cat_id, 0) + 1

    return idx


def compute_team_workload(
    *,
    governance: Governance | None,
    dispatch_profiles: Sequence[MemberDispatchProfile],
    pr_assignees: Sequence[PrAssignee],
    issue_assignees: Sequence[IssueAssignee],
    open_pr_nums: set[int],
    open_issue_nums: set[int],
    courts: Mapping[int, PrCourtStatus],
    aliases: Sequence[PersonAlias] = (),
    now: datetime | None = None,
) -> list[MemberWorkload]:
    """Build per-member capacity, active load, OOO, and review-exclusion status."""
    now = now or utc_now()
    today_iso = now.date().isoformat()

    alias_by_low = {a.login.lower(): a.alias for a in aliases}
    prof_by_low = {p.login.lower(): p for p in dispatch_profiles}
    gov_members: dict[str, tuple[str, str, list[str]]] = {}
    if governance is not None:
        for m in governance.members:
            low = m.login.lower()
            prev = gov_members.get(low)
            areas = sorted(set((prev[2] if prev else []) + list(m.areas)))
            gov_members[low] = (m.login, m.role, areas)

    # Union all known logins (governance, dispatch profiles, active PR/issue assignees)
    display_by_low: dict[str, str] = {}
    for low, (disp, _, _) in gov_members.items():
        display_by_low[low] = disp
    for low, prof in prof_by_low.items():
        display_by_low.setdefault(low, prof.login)
    for pa in pr_assignees:
        if pa.number in open_pr_nums:
            display_by_low.setdefault(pa.login.lower(), pa.login)
    for ia in issue_assignees:
        if ia.number in open_issue_nums:
            display_by_low.setdefault(ia.login.lower(), ia.login)

    reviews_by_low: dict[str, set[int]] = {}
    waiting_reviews_by_low: dict[str, set[int]] = {}
    owned_prs_by_low: dict[str, set[int]] = {}
    for pa in pr_assignees:
        if pa.number not in open_pr_nums:
            continue
        low = pa.login.lower()
        if pa.role == "reviewer":
            reviews_by_low.setdefault(low, set()).add(pa.number)
            st = courts.get(pa.number)
            if st and st.court == "reviewer":
                waiting_reviews_by_low.setdefault(low, set()).add(pa.number)
        elif pa.role == "owner":
            owned_prs_by_low.setdefault(low, set()).add(pa.number)

    owned_issues_by_low: dict[str, set[int]] = {}
    for ia in issue_assignees:
        if ia.number not in open_issue_nums:
            continue
        owned_issues_by_low.setdefault(ia.login.lower(), set()).add(ia.number)

    out: list[MemberWorkload] = []
    for low, disp in display_by_low.items():
        prof = prof_by_low.get(low)
        _, role, areas = gov_members.get(low, (disp, "", []))
        rev_cap = prof.weekly_review_cap if prof else 6
        own_cap = prof.weekly_owner_cap if prof else 4
        ooo_until = prof.ooo_until if prof else None
        is_ooo = bool(ooo_until and ooo_until >= today_iso)
        is_bot = is_bot_login(disp)
        excluded = (
            bool(prof.exclude_from_review) if prof is not None else False
        ) or is_bot
        exclude_reason = (prof.exclude_reason if prof else "") or (
            "bot" if is_bot else ""
        )

        active_rev = len(reviews_by_low.get(low, ()))
        waiting_rev = len(waiting_reviews_by_low.get(low, ()))
        owned_pr = len(owned_prs_by_low.get(low, ()))
        owned_iss = len(owned_issues_by_low.get(low, ()))

        rev_ratio = active_rev / max(rev_cap, 1) if rev_cap > 0 else float(active_rev)
        own_ratio = (
            (owned_pr + 0.5 * owned_iss) / max(own_cap, 1)
            if own_cap > 0
            else float(owned_pr)
        )
        load_ratio = round((rev_ratio + own_ratio) / 2.0, 2)

        if excluded:
            status: MemberLoadStatus = "excluded"
        elif is_ooo:
            status = "ooo"
        elif load_ratio >= 1.0 or (rev_cap > 0 and active_rev >= rev_cap):
            status = "overloaded"
        elif load_ratio >= 0.7:
            status = "busy"
        else:
            status = "available"

        out.append(
            MemberWorkload(
                login=disp,
                alias=alias_by_low.get(low, ""),
                role=role,
                areas=areas,
                focus_areas=list(prof.focus_areas) if prof else [],
                feishu_open_id=prof.feishu_open_id if prof else "",
                ooo_until=ooo_until,
                ooo_note=prof.ooo_note if prof else "",
                is_ooo=is_ooo,
                exclude_from_review=excluded,
                exclude_reason=exclude_reason,
                weekly_review_cap=rev_cap,
                weekly_owner_cap=own_cap,
                active_reviews=active_rev,
                waiting_on_me_reviews=waiting_rev,
                owned_prs=owned_pr,
                owned_issues=owned_iss,
                load_ratio=load_ratio,
                status=status,
            )
        )

    status_rank = {
        "overloaded": 0,
        "busy": 1,
        "available": 2,
        "ooo": 3,
        "excluded": 4,
    }
    out.sort(key=lambda w: (status_rank[w.status], -w.load_ratio, w.login.lower()))
    return out


def _matches_area(paths: Sequence[str], title_low: str, area: str) -> bool:
    tok = area.strip().lower().rstrip("/*")
    if not tok:
        return False
    if tok in title_low:
        return True
    return any(tok in p.lower() for p in paths)


def recommend_assignees(
    *,
    title: str,
    paths: Sequence[str],
    workloads: Sequence[MemberWorkload],
    category_reviewers: Sequence[str] = (),
    mainline_owner: str | None = None,
    exclude_logins: set[str] | frozenset[str] = frozenset(),
    affinity: ModuleAffinityIndex | None = None,
    category_id: str | None = None,
    code_owners: Sequence[str] = (),
    language: str = "en",
    limit: int = 3,
) -> list[AssigneeSuggestion]:
    """Rank up to ``limit`` team members by module affinity, domain fit, and live load."""
    excluded = {x.lower() for x in exclude_logins if x}
    cat_revs = {x.lower() for x in category_reviewers if x}
    owners_set = {x.lower().lstrip("@") for x in code_owners if x}
    ml_owner_low = mainline_owner.lower() if mainline_owner else ""
    title_low = title.lower()
    zh = language.lower().startswith("zh")

    # Deduplicate target modules of this PR with their specificity weights
    target_mods: dict[str, float] = {}
    for p in paths:
        for mod, mw in _module_prefixes(p):
            if mw > target_mods.get(mod, 0.0):
                target_mods[mod] = mw

    scored: list[AssigneeSuggestion] = []
    for w in workloads:
        low = w.login.lower()
        if (
            low in excluded
            or w.is_ooo
            or w.exclude_from_review
            or is_bot_login(w.login)
        ):
            continue
        score = 10.0
        reasons: list[str] = []

        # 1. Historical review & contribution affinity on the exact touched modules
        if affinity is not None and target_mods:
            r_scores = affinity.review_score.get(low, {})
            r_counts = affinity.review_prs.get(low, {})
            best_rev_mod = ""
            best_rev_val = 0.0
            for mod, mw in target_mods.items():
                val = r_scores.get(mod, 0.0) * mw
                if val > best_rev_val:
                    best_rev_val = val
                    best_rev_mod = mod
            if best_rev_val > 0 and best_rev_mod:
                score += min(45.0, round(best_rev_val * 10.0, 1))
                cnt = r_counts.get(best_rev_mod, 1)
                reasons.append(
                    f"审过 {best_rev_mod} ({cnt}次)"
                    if zh
                    else f"reviewed {best_rev_mod} ({cnt}x)"
                )

            c_scores = affinity.contrib_score.get(low, {})
            c_counts = affinity.contrib_prs.get(low, {})
            best_con_mod = ""
            best_con_val = 0.0
            for mod, mw in target_mods.items():
                val = c_scores.get(mod, 0.0) * mw
                if val > best_con_val:
                    best_con_val = val
                    best_con_mod = mod
            if best_con_val > 0 and best_con_mod:
                score += min(40.0, round(best_con_val * 7.0, 1))
                cnt = c_counts.get(best_con_mod, 1)
                reasons.append(
                    f"贡献过 {best_con_mod} ({cnt} PR)"
                    if zh
                    else f"contributed to {best_con_mod} ({cnt} PRs)"
                )

        # 2. Same-category historical reviews
        if affinity is not None and category_id:
            cat_cnt = affinity.category_reviews.get(low, {}).get(category_id, 0)
            if cat_cnt > 0:
                score += min(24.0, cat_cnt * 6.0)
                reasons.append(
                    f"同类评审 {cat_cnt}次" if zh else f"{cat_cnt} similar reviews"
                )

        # 3. Static domain & CODEOWNERS signals
        if low in owners_set:
            score += 30.0
            reasons.append("CODEOWNERS")
        if any(_matches_area(paths, title_low, a) for a in w.areas):
            score += 30.0
            reasons.append("负责模块" if zh else "area match")
        if low in cat_revs:
            score += 25.0
            reasons.append("分类评审人" if zh else "category reviewer")
        if any(_matches_area(paths, title_low, a) for a in w.focus_areas):
            score += 20.0
            reasons.append("关注领域" if zh else "focus area")
        if ml_owner_low and low == ml_owner_low:
            score += 12.0
            reasons.append("主线负责人" if zh else "mainline owner")

        # 4. Workload penalty to spread reviews across qualified teammates
        penalty = round(w.load_ratio * 35.0 + w.active_reviews * 1.5, 1)
        if w.status == "overloaded":
            penalty += 25.0
        score = round(score - penalty, 1)

        load_txt = (
            f"在审 {w.active_reviews}/{w.weekly_review_cap}"
            if zh
            else f"{w.active_reviews}/{w.weekly_review_cap} reviews"
        )
        reason = " · ".join(reasons[:2] + [load_txt]) if reasons else load_txt
        scored.append(
            AssigneeSuggestion(
                login=w.login,
                alias=w.alias,
                score=score,
                reason=reason,
                load_status=w.status,
                active_reviews=w.active_reviews,
                weekly_review_cap=w.weekly_review_cap,
            )
        )

    scored.sort(key=lambda s: (-s.score, s.active_reviews, s.login.lower()))
    return scored[:limit]


def compute_dispatch_radar(
    *,
    repo: str,
    open_prs: Sequence[PrSnapshot],
    courts: Mapping[int, PrCourtStatus],
    pr_evals: Mapping[int, Evaluation],
    pr_alignments: Mapping[int, PrMainlineMatch],
    roadmap: MainlineRoadmap | None,
    open_issues: Sequence[IssueSnapshot],
    issue_evals: Mapping[int, IssueEvaluation],
    issue_assignees: Sequence[IssueAssignee],
    pr_suggestions: Mapping[int, list[AssigneeSuggestion]],
    issue_suggestions: Mapping[int, list[AssigneeSuggestion]],
    now: datetime | None = None,
) -> list[SlaAlert]:
    """Identify SLA breaches, critical-path blockers, and unowned P0/P1 issues."""
    now = now or utc_now()
    ml_by_id = {m.id: m for m in roadmap.mainlines} if roadmap else {}
    alerts: list[SlaAlert] = []

    for pr in open_prs:
        st = courts.get(pr.number)
        if st is None:
            continue
        ev = pr_evals.get(pr.number)
        tier = ev.tier if ev else None
        match = pr_alignments.get(pr.number)
        ml = ml_by_id.get(match.mainline_id) if match and match.mainline_id else None
        is_crit = bool(match and match.alignment == "critical_path") or tier == "P0"
        rec_login = (
            pr_suggestions[pr.number][0].login
            if pr_suggestions.get(pr.number)
            else None
        )

        if st.court == "triage" and (st.overdue or is_crit):
            alerts.append(
                SlaAlert(
                    kind="unstaffed_pr",
                    severity="critical" if is_crit else "warn",
                    repo=repo,
                    number=pr.number,
                    item_type="pr",
                    title=pr.title,
                    mainline_title=ml.title if ml else None,
                    ball_in_court=st.court,
                    waiting_hours=st.waiting_hours,
                    sla_hours=st.sla_hours,
                    holders=[],
                    recommended_assignee=rec_login,
                    summary=f"PR #{pr.number} has no owner/reviewer ({st.waiting_hours:.0f}h waiting)",
                )
            )
        elif st.court == "reviewer" and st.overdue:
            alerts.append(
                SlaAlert(
                    kind="review_overdue",
                    severity="critical" if is_crit else "warn",
                    repo=repo,
                    number=pr.number,
                    item_type="pr",
                    title=pr.title,
                    mainline_title=ml.title if ml else None,
                    ball_in_court=st.court,
                    waiting_hours=st.waiting_hours,
                    sla_hours=st.sla_hours,
                    holders=list(st.holders),
                    recommended_assignee=rec_login,
                    summary=f"Review waiting {st.waiting_hours:.0f}h (SLA {st.sla_hours:.0f}h)",
                )
            )
        elif st.court == "ci" and is_crit:
            alerts.append(
                SlaAlert(
                    kind="ci_blocked_critical",
                    severity="critical",
                    repo=repo,
                    number=pr.number,
                    item_type="pr",
                    title=pr.title,
                    mainline_title=ml.title if ml else None,
                    ball_in_court=st.court,
                    waiting_hours=st.waiting_hours,
                    sla_hours=st.sla_hours,
                    holders=list(st.holders),
                    recommended_assignee=None,
                    summary=f"Critical PR #{pr.number} blocked by failing CI ({st.waiting_hours:.0f}h)",
                )
            )

    assigned_issues = {a.number for a in issue_assignees}
    for iss in open_issues:
        if iss.number in assigned_issues:
            continue
        iev = issue_evals.get(iss.number)
        if iev is None or iev.tier not in ("P0", "P1"):
            continue
        ref_t = iss.updated_at or iss.created_at or now
        wait_h = round(max(0.0, (now - ref_t).total_seconds() / 3600.0), 1)
        sla = 24.0 if iev.tier == "P0" else 48.0
        rec_login = (
            issue_suggestions[iss.number][0].login
            if issue_suggestions.get(iss.number)
            else None
        )
        alerts.append(
            SlaAlert(
                kind="unowned_p0_issue",
                severity="critical" if iev.tier == "P0" else "warn",
                repo=repo,
                number=iss.number,
                item_type="issue",
                title=iss.title,
                mainline_title=None,
                ball_in_court="triage",
                waiting_hours=wait_h,
                sla_hours=sla,
                holders=[],
                recommended_assignee=rec_login,
                summary=f"{iev.tier} issue #{iss.number} has no owner yet",
            )
        )

    sev_rank = {"critical": 0, "warn": 1}
    alerts.sort(key=lambda a: (sev_rank[a.severity], -a.waiting_hours))
    return alerts


def compute_my_desk(
    *,
    login: str,
    open_prs: Sequence[PrSnapshot],
    courts: Mapping[int, PrCourtStatus],
    pr_assignees: Sequence[PrAssignee],
    pr_evals: Mapping[int, Evaluation],
    pr_alignments: Mapping[int, PrMainlineMatch],
    roadmap: MainlineRoadmap | None,
    reconciliation: MainlineReconciliation | None,
    open_issues: Sequence[IssueSnapshot],
    issue_assignees: Sequence[IssueAssignee],
    issue_evals: Mapping[int, IssueEvaluation],
    workloads: Sequence[MemberWorkload],
) -> MyDeskView:
    """Group personal responsibilities into 4 crisp action buckets."""
    low = login.lower()
    my_w = next((w for w in workloads if w.login.lower() == low), None)
    ml_by_id = {m.id: m for m in roadmap.mainlines} if roadmap else {}

    by_pr: dict[int, list[PrAssignee]] = {}
    for a in pr_assignees:
        by_pr.setdefault(a.number, []).append(a)

    blocking: list[MyDeskPrItem] = []
    need_action: list[MyDeskPrItem] = []
    ready: list[MyDeskPrItem] = []

    for pr in open_prs:
        st = courts.get(pr.number)
        if st is None:
            continue
        pas = by_pr.get(pr.number, [])
        is_author = pr.author.lower() == low
        is_owner = any(a.login.lower() == low and a.role == "owner" for a in pas)
        is_reviewer = any(a.login.lower() == low and a.role == "reviewer" for a in pas)
        if not (is_author or is_owner or is_reviewer):
            continue

        ev = pr_evals.get(pr.number)
        match = pr_alignments.get(pr.number)
        ml = ml_by_id.get(match.mainline_id) if match and match.mainline_id else None
        is_crit = bool(match and match.alignment == "critical_path")
        item = MyDeskPrItem(
            number=pr.number,
            title=pr.title,
            url=pr.url,
            court=st.court,
            waiting_hours=st.waiting_hours,
            overdue=st.overdue,
            tier=ev.tier if ev else None,
            mainline_title=ml.title if ml else None,
            critical_path=is_crit,
        )

        if st.court == "reviewer" and (is_reviewer or is_owner):
            item.reason = "Waiting on your review"
            blocking.append(item)
        elif st.court in ("author", "ci") and (is_author or is_owner):
            item.reason = "CI failing" if st.court == "ci" else "Needs author update"
            need_action.append(item)
        elif st.court == "merge" and (is_owner or is_reviewer or is_author):
            item.reason = "Ready to merge"
            ready.append(item)

    def _sort_pr(item: MyDeskPrItem) -> tuple[int, int, float]:
        tier_rank = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}.get(item.tier or "", 4)
        return (0 if item.critical_path else 1, tier_rank, -item.waiting_hours)

    blocking.sort(key=_sort_pr)
    need_action.sort(key=_sort_pr)
    ready.sort(key=_sort_pr)

    my_tasks: list[MyDeskTaskItem] = []
    if roadmap is not None:
        prog_map = reconciliation.deliverable_progress if reconciliation else {}
        for ml in roadmap.mainlines:
            if ml.status != "active":
                continue
            for d in ml.deliverables:
                if d.owner and d.owner.lower() == low:
                    prog = prog_map.get(d.id)
                    stage = prog.stage if prog else "gap"
                    if stage == "done":
                        continue
                    my_tasks.append(
                        MyDeskTaskItem(
                            kind="deliverable",
                            id=d.id,
                            title=d.title,
                            subtitle=f"[{ml.priority}] {ml.title}",
                            stage=stage,
                            tier=ml.priority,
                            critical_path=d.critical_path,
                        )
                    )

    my_issue_nums = {a.number for a in issue_assignees if a.login.lower() == low}
    for iss in open_issues:
        if iss.number not in my_issue_nums:
            continue
        iev = issue_evals.get(iss.number)
        my_tasks.append(
            MyDeskTaskItem(
                kind="issue",
                id=f"issue-{iss.number}",
                number=iss.number,
                title=iss.title,
                subtitle=f"Issue #{iss.number}",
                stage="assigned",
                tier=iev.tier if iev else None,
                critical_path=bool(iev and iev.tier == "P0"),
            )
        )

    return MyDeskView(
        login=login,
        is_ooo=bool(my_w and my_w.is_ooo),
        ooo_until=my_w.ooo_until if my_w else None,
        blocking_others=blocking[:10],
        my_prs_need_action=need_action[:10],
        ready_to_land=ready[:10],
        my_tasks=my_tasks[:12],
    )


# ---- Feishu Interactive Card builders ------------------------------------------------


def build_digest_action_items(
    *,
    open_prs: Sequence[PrSnapshot],
    courts: Mapping[int, PrCourtStatus],
    pr_suggestions: Mapping[int, list[AssigneeSuggestion]],
    workloads: Sequence[MemberWorkload] = (),
    feishu_ids: Mapping[str, str] | None = None,
    language: str = "zh",
    max_actions: int = 5,
    max_suggestions: int = 3,
    base_url: str = "",
    repo: str = "",
    tracked_prs: Collection[int] = (),
    pr_alignments: Mapping[int, PrMainlineMatch] | None = None,
    pr_evals: Mapping[int, Evaluation] | None = None,
    now: datetime | None = None,
    stale_days: int = 14,
) -> tuple[list[str], list[str]]:
    """Build concise, person-assigned daily action bullets and short suggestions.

    Prioritizes PRs actively tracked in Scrum / planning docs first, followed by
    active mainline PRs (``critical_path`` then ``on_track``) and other non-stale
    PRs. Long-inactive stale PRs (> ``stale_days`` and not tracked in Scrum docs)
    are demoted out of the core action list into a single concise reminder.
    """
    zh = language.lower().startswith("zh")
    fid_map = {k.lower(): v for k, v in (feishu_ids or {}).items() if v}
    b = (base_url or "").rstrip("/")
    tracked_set = {int(n) for n in tracked_prs}
    align_map = pr_alignments or {}
    eval_map = pr_evals or {}
    stale_hours = max(1, stale_days) * 24.0
    tier_rank = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

    def _who(login: str) -> str:
        oid = fid_map.get(login.lower(), "")
        if oid.lower().startswith("ou_"):
            return f"<at id={oid}></at> (@{login})"
        return f"**@{login}**"

    def _pr_ref(num: int, pr_repo: str) -> str:
        r = pr_repo or repo
        if b and r:
            return f"[#{num}]({b}/pr/{r}/{num})"
        return f"**#{num}**"

    def _is_stale(pr: PrSnapshot, st: PrCourtStatus) -> bool:
        if any("stale" in lbl.lower() for lbl in (pr.labels or [])):
            return True
        if now is not None and pr.updated_at is not None:
            inactive_h = max(0.0, (now - pr.updated_at).total_seconds() / 3600.0)
            return inactive_h >= stale_hours
        return st.waiting_hours >= stale_hours

    pr_by_num = {p.number: p for p in open_prs}
    # Sort tuple: (priority_group, court_rank, eval_tier_rank, -capped_wait, -num, line)
    active_actions: list[tuple[int, int, int, float, int, str]] = []
    stale_fallback: list[tuple[int, int, int, float, int, str]] = []
    stale_prs: list[tuple[float, PrSnapshot]] = []

    for num, st in courts.items():
        pr = pr_by_num.get(num)
        if pr is None:
            continue
        is_tracked = num in tracked_set
        match = align_map.get(num)
        alignment = match.alignment if match is not None else "off_track"
        ev = eval_map.get(num)
        t_rank = tier_rank.get(ev.tier if ev else "", 4)
        stale = (not is_tracked) and _is_stale(pr, st)

        if is_tracked:
            group = 0
            tag = "📋[Scrum] "
        elif alignment == "critical_path":
            group = 1
            tag = "🎯[关键路径] " if zh else "🎯[Critical] "
        elif alignment == "on_track":
            group = 2
            tag = "[主线] " if zh else "[Mainline] "
        else:
            group = 3
            tag = ""

        short_title = pr.title[:48] + ("…" if len(pr.title) > 48 else "")
        ref = _pr_ref(num, pr.repo)
        line = ""
        court_rank = 4
        if st.court == "merge":
            holders = st.holders or [pr.author]
            who_str = _who(holders[0])
            line = (
                f"✅ {tag}{who_str} 调度合入 {ref} {short_title}"
                if zh
                else f"✅ {tag}{who_str} merge {ref} {short_title}"
            )
            court_rank = 0
        elif st.court == "reviewer" and st.holders:
            who_str = " / ".join(_who(h) for h in st.holders[:2])
            icon = "🔴" if (st.overdue and not stale) else "👀"
            wait = f"{int(st.waiting_hours)}h"
            line = (
                f"{icon} {tag}{who_str} 评审 {ref} {short_title}（已等 {wait}）"
                if zh
                else f"{icon} {tag}{who_str} review {ref} {short_title} ({wait})"
            )
            court_rank = 1
        elif st.court == "ci":
            holders = st.holders or [pr.author]
            who_str = _who(holders[0])
            line = (
                f"🔧 {tag}{who_str} 处理 CI 阻塞 {ref} {short_title}"
                if zh
                else f"🔧 {tag}{who_str} fix CI on {ref} {short_title}"
            )
            court_rank = 2
        elif st.court == "triage":
            rec = pr_suggestions.get(num, [])
            if rec:
                rec_who = _who(rec[0].login)
                line = (
                    f"📌 {tag}{ref} 待分配 → 建议 {rec_who}（{short_title}）"
                    if zh
                    else f"📌 {tag}{ref} unstaffed → suggest {rec_who} ({short_title})"
                )
            else:
                line = (
                    f"📌 {tag}{ref} 待分诊认领（{short_title}）"
                    if zh
                    else f"📌 {tag}{ref} needs triage ({short_title})"
                )
            court_rank = 3
        elif st.court == "author" and is_tracked:
            # Scrum-tracked PR waiting on author still deserves visibility in core actions
            who_str = _who(pr.author)
            line = (
                f"✍️ {tag}{who_str} 跟进修改 {ref} {short_title}"
                if zh
                else f"✍️ {tag}{who_str} update {ref} {short_title}"
            )
            court_rank = 3

        if stale:
            inactive_h = (
                max(0.0, (now - pr.updated_at).total_seconds() / 3600.0)
                if (now is not None and pr.updated_at is not None)
                else st.waiting_hours
            )
            stale_prs.append((inactive_h, pr))
            if line:
                stale_fallback.append(
                    (
                        group,
                        court_rank,
                        t_rank,
                        -min(st.waiting_hours, 168.0),
                        -num,
                        line,
                    )
                )
        elif line:
            active_actions.append(
                (group, court_rank, t_rank, -min(st.waiting_hours, 168.0), -num, line)
            )

    active_actions.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4]))
    chosen = active_actions[:max_actions]
    if not chosen and stale_fallback:
        stale_fallback.sort(key=lambda x: (x[0], x[1], x[2], x[3], x[4]))
        chosen = stale_fallback[:max_actions]
    action_lines = [row[5] for row in chosen]

    suggestions: list[str] = []
    if stale_prs:
        stale_prs.sort(key=lambda x: -x[0])
        sample_refs = "、".join(_pr_ref(p.number, p.repo) for _, p in stale_prs[:3])
        if not zh:
            sample_refs = ", ".join(_pr_ref(p.number, p.repo) for _, p in stale_prs[:3])
        more = (
            f" 等共 **{len(stale_prs)}** 个"
            if len(stale_prs) > 3
            else f"（共 **{len(stale_prs)}** 个）"
        )
        suggestions.append(
            f"⏳ 长期未更新提醒（>{stale_days} 天，非 Scrum 核心）：{sample_refs}{more}，建议确认关闭或推进。"
            if zh
            else f"⏳ Stale PR reminder (>{stale_days}d, non-Scrum): {sample_refs} ({len(stale_prs)} total) — consider closing or nudging."
        )
    overloaded = [w for w in workloads if w.status == "overloaded" and not w.is_ooo]
    available = [
        w
        for w in workloads
        if w.status == "available" and not w.is_ooo and not w.exclude_from_review
    ]
    if overloaded and available:
        ov = overloaded[0]
        av = available[0]
        suggestions.append(
            f"{_who(ov.login)} 当前在审 {ov.active_reviews}/{ov.weekly_review_cap} 偏高，建议把部分待审 PR 分担给 {_who(av.login)}（{av.active_reviews}/{av.weekly_review_cap}）。"
            if zh
            else f"{_who(ov.login)} is overloaded ({ov.active_reviews}/{ov.weekly_review_cap}); consider rebalancing to {_who(av.login)} ({av.active_reviews}/{av.weekly_review_cap})."
        )
    ready_cnt = sum(
        1
        for num, st in courts.items()
        if st.court == "merge"
        and num in pr_by_num
        and not _is_stale(pr_by_num[num], st)
    )
    if ready_cnt > 0:
        suggestions.append(
            f"有 **{ready_cnt}** 个活跃 PR 已就绪可合入，建议优先推进合入以减少分支冲突。"
            if zh
            else f"**{ready_cnt}** active PR(s) are ready to merge; prioritize landing them first."
        )
    triage_cnt = sum(
        1
        for num, st in courts.items()
        if st.court == "triage"
        and num in pr_by_num
        and not _is_stale(pr_by_num[num], st)
    )
    if triage_cnt >= 3:
        suggestions.append(
            f"当前有 **{triage_cnt}** 个活跃待分诊 PR，可在机器人对话中直接回复「一键按推荐分配」或指定评审人。"
            if zh
            else f"**{triage_cnt}** active PRs need triage; reply to the bot to assign reviewers quickly."
        )
    return action_lines, suggestions[:max_suggestions]


def render_digest_markdown(
    repo: str,
    *,
    focus_ratio: FocusRatio,
    summaries: Sequence[MainlineSummary],
    court_counts: Mapping[str, int],
    sla_alerts: Sequence[SlaAlert],
    gaps_count: int,
    action_items: Sequence[str] = (),
    suggestions: Sequence[str] = (),
    dashboard_url: str = "",
    language: str = "en",
) -> str:
    """Render a concise, person-assigned Markdown digest shared between UI preview and Feishu card."""
    zh = language.lower().startswith("zh")
    total_open = max(focus_ratio.total_open, 1)
    aligned_pct = round(
        ((focus_ratio.critical_path + focus_ratio.on_track) / total_open) * 100
    )
    if zh:
        lines: list[str] = [
            f"**`{repo}`** · 主线聚焦 **{aligned_pct}%**（关键 {focus_ratio.critical_path} / 主线 {focus_ratio.on_track} / 非主线 {focus_ratio.off_track}）",
            (
                f"流转：待分诊 `{court_counts.get('triage', 0)}` · "
                f"待评审 `{court_counts.get('reviewer', 0)}` · "
                f"待作者 `{court_counts.get('author', 0)}` · "
                f"CI 阻塞 `{court_counts.get('ci', 0)}` · "
                f"可合入 `{court_counts.get('merge', 0)}`"
            ),
        ]
    else:
        lines = [
            f"**`{repo}`** · Focus **{aligned_pct}%** ({focus_ratio.critical_path} critical / {focus_ratio.on_track} on-track / {focus_ratio.off_track} off-track)",
            (
                f"Pipeline: Triage `{court_counts.get('triage', 0)}` · "
                f"Review `{court_counts.get('reviewer', 0)}` · "
                f"Author `{court_counts.get('author', 0)}` · "
                f"CI `{court_counts.get('ci', 0)}` · "
                f"Merge `{court_counts.get('merge', 0)}`"
            ),
        ]

    if action_items:
        lines.append(
            "\n**今日优先行动（指定到人）：**"
            if zh
            else "\n**Today's Priority Actions (By Owner):**"
        )
        for item in list(action_items)[:5]:
            lines.append(f"- {item}")
    elif sla_alerts:
        lines.append(
            f"\n**SLA 预警 ({len(sla_alerts)})：**"
            if zh
            else f"\n**SLA Alerts ({len(sla_alerts)}):**"
        )
        for al in sla_alerts[:4]:
            badge = "🔴" if al.severity == "critical" else "🟡"
            who = (
                " ".join(f"**@{h}**" for h in al.holders[:2])
                if al.holders
                else (
                    f"→ **@{al.recommended_assignee}**"
                    if al.recommended_assignee
                    else ""
                )
            )
            lines.append(f"- {badge} {al.summary} {who}".strip())
    else:
        lines.append(
            "\n✅ 当前无紧急阻塞项。" if zh else "\n✅ No urgent blockers right now."
        )

    active = [s for s in summaries if s.status == "active"]
    if active:
        lines.append("\n**重点主线：**" if zh else "\n**Key Mainlines:**")
        for s in active[:3]:
            if zh:
                gap_txt = f" · 缺口 {s.gap_count}" if s.gap_count else ""
                lines.append(
                    f"- [{s.priority}] **{s.title}** {s.progress_pct}%（{s.done_deliverables}/{s.total_deliverables} · PR {s.open_pr_count}{gap_txt}）"
                )
            else:
                gap_txt = f" · {s.gap_count} gaps" if s.gap_count else ""
                lines.append(
                    f"- [{s.priority}] **{s.title}** {s.progress_pct}% ({s.done_deliverables}/{s.total_deliverables} · {s.open_pr_count} PRs{gap_txt})"
                )

    if suggestions:
        lines.append("\n**今日建议：**" if zh else "\n**Suggestions:**")
        for sug in list(suggestions)[:3]:
            lines.append(f"- 💡 {sug}")
    elif gaps_count > 0:
        lines.append(
            f"\n💡 尚有 **{gaps_count}** 项规划交付物未启动。"
            if zh
            else f"\n💡 **{gaps_count}** planned deliverable(s) not started yet."
        )

    if dashboard_url:
        lines.append(
            f"\n[打开任务管理中心]({dashboard_url})"
            if zh
            else f"\n[Open Task Center]({dashboard_url})"
        )
    return "\n".join(lines)


def build_feishu_digest_card(
    repo: str,
    *,
    focus_ratio: FocusRatio,
    summaries: Sequence[MainlineSummary],
    court_counts: Mapping[str, int],
    sla_alerts: Sequence[SlaAlert],
    gaps_count: int,
    action_items: Sequence[str] = (),
    suggestions: Sequence[str] = (),
    dashboard_url: str = "",
    language: str = "en",
) -> dict[str, Any]:
    """Build a concise, person-assigned Feishu Interactive Card for daily/weekly digest."""
    zh = language.lower().startswith("zh")
    has_crit = any(a.severity == "critical" for a in sla_alerts)
    template = "red" if has_crit else ("orange" if sla_alerts else "blue")
    md = render_digest_markdown(
        repo,
        focus_ratio=focus_ratio,
        summaries=summaries,
        court_counts=court_counts,
        sla_alerts=sla_alerts,
        gaps_count=gaps_count,
        action_items=action_items,
        suggestions=suggestions,
        dashboard_url=dashboard_url,
        language=language,
    )
    title = f"每日进展简报 · {repo}" if zh else f"Daily Progress Digest · {repo}"
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "elements": [{"tag": "markdown", "content": md}],
    }


def build_feishu_sla_alert_card(
    repo: str,
    alerts: Sequence[SlaAlert],
    *,
    dashboard_url: str = "",
    language: str = "en",
) -> dict[str, Any]:
    """Build a focused Feishu Interactive Card for urgent SLA alerts."""
    zh = language.lower().startswith("zh")
    lines = [
        f"**`{repo}` 当前有 {len(alerts)} 条 SLA 阻塞预警：**"
        if zh
        else f"**{len(alerts)} active SLA alert(s) in `{repo}`:**"
    ]
    for al in alerts[:8]:
        badge = "🔴" if al.severity == "critical" else "🟡"
        if zh:
            holders = (
                f"（当前责任人：{', '.join('@' + h for h in al.holders)}）"
                if al.holders
                else ""
            )
            rec = (
                f" · 建议指派：@{al.recommended_assignee}"
                if al.recommended_assignee
                else ""
            )
        else:
            holders = (
                f" (holders: {', '.join('@' + h for h in al.holders)})"
                if al.holders
                else ""
            )
            rec = (
                f" · suggested: @{al.recommended_assignee}"
                if al.recommended_assignee
                else ""
            )
        lines.append(f"- {badge} **{al.title}** — {al.summary}{holders}{rec}")
    if dashboard_url:
        lines.append(
            f"\n[查看 SLA 雷达]({dashboard_url})"
            if zh
            else f"\n[Open SLA Radar]({dashboard_url})"
        )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"SLA 瓶颈告警 · {repo}"
                if zh
                else f"SLA Radar Alert · {repo}",
            },
            "template": "red"
            if any(a.severity == "critical" for a in alerts)
            else "orange",
        },
        "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
    }


def build_feishu_assignment_card(
    repo: str,
    *,
    kind: Literal["pr", "issue"],
    number: int,
    title: str,
    role: str,
    assignee_login: str,
    assigned_by: str,
    feishu_open_id: str = "",
    assigned_by_open_id: str = "",
    reason: str = "",
    dashboard_url: str = "",
    language: str = "en",
) -> dict[str, Any]:
    """Build a concise Feishu notification card when a task is dispatched."""
    zh = language.lower().startswith("zh")
    oid = (feishu_open_id or "").strip()
    mention = (
        f"<at id={oid}></at> (@{assignee_login})"
        if oid.lower().startswith("ou_")
        else f"**@{assignee_login}**"
    )
    by_oid = (assigned_by_open_id or "").strip()
    by_mention = (
        f"<at id={by_oid}></at> (@{assigned_by})"
        if by_oid.lower().startswith("ou_")
        else f"@{assigned_by}"
    )
    prefix = "PR" if kind == "pr" else "Issue"
    item_label = f"{repo} {prefix} #{number}"
    item_md = (
        f"[{item_label}]({dashboard_url})" if dashboard_url else f"**{item_label}**"
    )
    if zh:
        role_zh = {"owner": "负责人", "reviewer": "审阅者", "triager": "分诊人"}.get(
            role, role
        )
        lines = [
            f"{mention} 已被指派为 {item_md} 的 **{role_zh}**",
            f"**标题：** {title}",
            f"**指派人：** {by_mention}",
        ]
        if reason:
            lines.append(f"**说明：** {reason}")
        if dashboard_url:
            lines.append(f"[在控制台查看 {prefix}]({dashboard_url})")
        header_title = f"任务指派通知 · {prefix} #{number}"
    else:
        lines = [
            f"{mention} was assigned as **{role}** on {item_md}",
            f"**Title:** {title}",
            f"**Dispatched by:** {by_mention}",
        ]
        if reason:
            lines.append(f"**Note:** {reason}")
        if dashboard_url:
            lines.append(f"[Open {prefix} in Dashboard]({dashboard_url})")
        header_title = f"Task Dispatched · {prefix} #{number}"
    elements: list[dict[str, Any]] = [{"tag": "markdown", "content": "\n".join(lines)}]
    if kind == "pr" and repo and number > 0:
        from .feishu_prefs import feishu_button

        elements.append(
            {
                "tag": "action",
                "actions": [
                    feishu_button(
                        "👀 启动智能体评审" if zh else "👀 Start agent review",
                        {"am_action": "start_review", "repo": repo, "number": number},
                        kind="primary",
                    )
                ],
            }
        )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
            "template": "indigo",
        },
        "elements": elements,
    }


def build_feishu_personal_progress_card(
    repo: str,
    *,
    login: str,
    desk: MyDeskView,
    merged_deliverables: Sequence[str] = (),
    suggestions: Sequence[str] = (),
    dashboard_url: str = "",
    base_url: str = "",
    language: str = "zh",
) -> dict[str, Any]:
    """Build a concise direct Feishu DM card with one member's reviews, blockers, and suggestions."""
    zh = language.lower().startswith("zh")
    b = (base_url or "").rstrip("/")
    if not b and dashboard_url and "://" in dashboard_url:
        # Derive origin from dashboard_url (e.g. https://host/roadmap?... -> https://host)
        scheme, rest = dashboard_url.split("://", 1)
        b = f"{scheme}://{rest.split('/', 1)[0]}"

    def _pr_md(num: int) -> str:
        return f"[PR #{num}]({b}/pr/{repo}/{num})" if b else f"PR **#{num}**"

    if zh:
        lines: list[str] = [f"**@{login}** 在 `{repo}` 的今日待办提醒："]
        if desk.blocking_others:
            lines.append(f"\n**待你审阅 ({len(desk.blocking_others)}):**")
            for p in desk.blocking_others[:5]:
                overdue = " 🔴超时" if p.overdue else ""
                lines.append(
                    f"- {_pr_md(p.number)} {p.title[:52]}（已等 {int(p.waiting_hours)}h{overdue}）"
                )
        if desk.ready_to_land:
            lines.append(f"\n**就绪待合入 ({len(desk.ready_to_land)}):**")
            for p in desk.ready_to_land[:3]:
                lines.append(f"- ✅ {_pr_md(p.number)} {p.title[:52]}")
        if desk.my_prs_need_action:
            lines.append(f"\n**你的 PR 待处理 ({len(desk.my_prs_need_action)}):**")
            for p in desk.my_prs_need_action[:4]:
                lines.append(f"- {_pr_md(p.number)} {p.title[:52]}（{p.court}）")
        if merged_deliverables:
            lines.append("\n**名下已合入可结项:**")
            for title in merged_deliverables[:3]:
                lines.append(f"- 🎉 {title}")
        if suggestions:
            lines.append("\n**行动建议：**")
            for s in list(suggestions)[:2]:
                lines.append(f"- 💡 {s}")
        if len(lines) == 1:
            lines.append("\n✅ 当前名下无阻塞或待处理 PR。")
        else:
            lines.append(
                "\n💬 可直接回复我操作：`帮我评审 #编号` / `把 #编号 改派给 @某人` / `把 #编号 加入合并队列`"
            )
        if dashboard_url:
            lines.append(f"\n[前往项目管理中心]({dashboard_url})")
        header_title = f"今日 Review 与待办提醒 · {repo}"
    else:
        lines = [f"**@{login}** daily action items in `{repo}`:"]
        if desk.blocking_others:
            lines.append(f"\n**Waiting on your review ({len(desk.blocking_others)}):**")
            for p in desk.blocking_others[:5]:
                overdue = " 🔴overdue" if p.overdue else ""
                lines.append(
                    f"- {_pr_md(p.number)} {p.title[:52]} ({int(p.waiting_hours)}h{overdue})"
                )
        if desk.ready_to_land:
            lines.append(f"\n**Ready to merge ({len(desk.ready_to_land)}):**")
            for p in desk.ready_to_land[:3]:
                lines.append(f"- ✅ {_pr_md(p.number)} {p.title[:52]}")
        if desk.my_prs_need_action:
            lines.append(
                f"\n**Your PRs needing action ({len(desk.my_prs_need_action)}):**"
            )
            for p in desk.my_prs_need_action[:4]:
                lines.append(f"- {_pr_md(p.number)} {p.title[:52]} ({p.court})")
        if merged_deliverables:
            lines.append("\n**Merged deliverables ready to close:**")
            for title in merged_deliverables[:3]:
                lines.append(f"- 🎉 {title}")
        if suggestions:
            lines.append("\n**Suggestions:**")
            for s in list(suggestions)[:2]:
                lines.append(f"- 💡 {s}")
        if len(lines) == 1:
            lines.append("\n✅ No blocking PRs or overdue items right now.")
        else:
            lines.append(
                "\n💬 Reply directly here: `review #N` / `reassign #N to @user` / `schedule merge #N`"
            )
        if dashboard_url:
            lines.append(f"\n[Open Project Hub]({dashboard_url})")
        header_title = f"Daily Review & Action Reminder · {repo}"
    has_urgent = any(p.overdue for p in desk.blocking_others) or any(
        p.court == "ci" for p in desk.my_prs_need_action
    )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
            "template": "orange" if has_urgent else "blue",
        },
        "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
    }


def category_reviewers_for(
    taxonomy: PrTaxonomy | None, classification: PrClassification | None
) -> list[str]:
    """Return configured default reviewers for a PR's effective category, if any."""
    if taxonomy is None or classification is None:
        return []
    cat = taxonomy.category(classification.effective_category)
    return list(cat.default_reviewers) if cat else []
