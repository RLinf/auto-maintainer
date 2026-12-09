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

from collections.abc import Mapping, Sequence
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
from .scoring import Evaluation
from .snapshot import IssueSnapshot, PrSnapshot

IssueRole = Literal["owner", "triager"]
BallInCourt = Literal["triage", "reviewer", "author", "ci", "merge"]
MemberLoadStatus = Literal["available", "busy", "overloaded", "ooo"]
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
    now: datetime | None = None,
) -> PrCourtStatus:
    """Determine where the ball sits for one open PR and whether it breached SLA."""
    now = now or utc_now()
    ref_time = pr.updated_at or pr.created_at or now
    waiting_hours = round(max(0.0, (now - ref_time).total_seconds() / 3600.0), 1)
    sla = _sla_hours(tier, critical_path)
    failing = any(c.failed for c in pr.checks)
    owners = [a.login for a in assignees if a.role == "owner"]
    reviewers = [a.login for a in assignees if a.role == "reviewer"]

    changes_requested = bool(pr.reviews and pr.reviews[-1].state == "CHANGES_REQUESTED")
    if (
        pr.is_draft
        or pr.mergeable == "CONFLICTING"
        or review_state == ReviewState.DRAFT
        or (review_state == ReviewState.UP_TO_DATE and changes_requested)
    ):
        court: BallInCourt = "author"
        holders = [pr.author]
    elif failing:
        court = "ci"
        holders = [pr.author]
    elif review_state == ReviewState.UP_TO_DATE:
        court = "merge"
        holders = owners or reviewers or [pr.author]
    elif not assignees:
        court = "triage"
        holders = []
    else:
        court = "reviewer"
        holders = reviewers or owners

    overdue = court in ("triage", "reviewer", "ci") and waiting_hours >= sla
    return PrCourtStatus(
        number=pr.number,
        court=court,
        waiting_hours=waiting_hours,
        sla_hours=sla,
        overdue=overdue,
        holders=holders,
    )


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
    """Build per-member capacity, active load, and OOO status."""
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

        if is_ooo:
            status: MemberLoadStatus = "ooo"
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

    status_rank = {"overloaded": 0, "busy": 1, "available": 2, "ooo": 3}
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
    limit: int = 3,
) -> list[AssigneeSuggestion]:
    """Rank up to ``limit`` team members by domain fit minus current workload."""
    excluded = {x.lower() for x in exclude_logins if x}
    cat_revs = {x.lower() for x in category_reviewers if x}
    ml_owner_low = mainline_owner.lower() if mainline_owner else ""
    title_low = title.lower()

    scored: list[AssigneeSuggestion] = []
    for w in workloads:
        low = w.login.lower()
        if low in excluded or w.is_ooo:
            continue
        score = 10.0
        reasons: list[str] = []

        if any(_matches_area(paths, title_low, a) for a in w.areas):
            score += 35.0
            reasons.append("area match")
        if low in cat_revs:
            score += 30.0
            reasons.append("category reviewer")
        if any(_matches_area(paths, title_low, a) for a in w.focus_areas):
            score += 20.0
            reasons.append("focus area")
        if ml_owner_low and low == ml_owner_low:
            score += 15.0
            reasons.append("mainline owner")

        penalty = round(w.load_ratio * 35.0, 1)
        if w.status == "overloaded":
            penalty += 20.0
        score = round(score - penalty, 1)

        load_txt = f"{w.active_reviews}/{w.weekly_review_cap} reviews"
        reason = " · ".join(reasons + [load_txt]) if reasons else load_txt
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


def render_digest_markdown(
    repo: str,
    *,
    focus_ratio: FocusRatio,
    summaries: Sequence[MainlineSummary],
    court_counts: Mapping[str, int],
    sla_alerts: Sequence[SlaAlert],
    gaps_count: int,
    dashboard_url: str = "",
) -> str:
    """Render a clean Markdown digest shared between UI preview and Feishu card."""
    total_open = max(focus_ratio.total_open, 1)
    aligned_pct = round(
        ((focus_ratio.critical_path + focus_ratio.on_track) / total_open) * 100
    )
    lines: list[str] = [
        f"**Repository:** `{repo}`",
        (
            f"**PR Focus:** {aligned_pct}% aligned "
            f"({focus_ratio.critical_path} critical · {focus_ratio.on_track} on-track · {focus_ratio.off_track} off-track)"
        ),
        (
            f"**Pipeline:** Triage `{court_counts.get('triage', 0)}` · "
            f"Review `{court_counts.get('reviewer', 0)}` · "
            f"CI `{court_counts.get('ci', 0)}` · "
            f"Merge `{court_counts.get('merge', 0)}`"
        ),
    ]
    active = [s for s in summaries if s.status == "active"]
    if active:
        lines.append("\n**Active Mainlines:**")
        for s in active[:6]:
            gap_txt = f" · {s.gap_count} gaps" if s.gap_count else ""
            lines.append(
                f"- **[{s.priority}] {s.title}**: {s.done_deliverables}/{s.total_deliverables} ({s.progress_pct}%) · {s.open_pr_count} open PRs{gap_txt}"
            )
    if sla_alerts:
        lines.append(f"\n**SLA Alerts ({len(sla_alerts)}):**")
        for al in sla_alerts[:5]:
            badge = "🔴" if al.severity == "critical" else "🟡"
            rec = f" → @{al.recommended_assignee}" if al.recommended_assignee else ""
            lines.append(f"- {badge} {al.summary}{rec}")
    elif gaps_count > 0:
        lines.append(f"\n**Roadmap Gaps:** {gaps_count} unstarted deliverable(s).")
    else:
        lines.append("\n✅ No SLA breaches detected.")
    if dashboard_url:
        lines.append(f"\n[Open Task Center]({dashboard_url})")
    return "\n".join(lines)


def build_feishu_digest_card(
    repo: str,
    *,
    focus_ratio: FocusRatio,
    summaries: Sequence[MainlineSummary],
    court_counts: Mapping[str, int],
    sla_alerts: Sequence[SlaAlert],
    gaps_count: int,
    dashboard_url: str = "",
) -> dict[str, Any]:
    """Build a Feishu Interactive Card for daily/weekly task center digest."""
    has_crit = any(a.severity == "critical" for a in sla_alerts)
    template = "red" if has_crit else ("orange" if sla_alerts else "blue")
    md = render_digest_markdown(
        repo,
        focus_ratio=focus_ratio,
        summaries=summaries,
        court_counts=court_counts,
        sla_alerts=sla_alerts,
        gaps_count=gaps_count,
        dashboard_url=dashboard_url,
    )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"Task Center Digest · {repo}"},
            "template": template,
        },
        "elements": [{"tag": "markdown", "content": md}],
    }


def build_feishu_sla_alert_card(
    repo: str, alerts: Sequence[SlaAlert], *, dashboard_url: str = ""
) -> dict[str, Any]:
    """Build a focused Feishu Interactive Card for urgent SLA alerts."""
    lines = [f"**{len(alerts)} active SLA alert(s) in `{repo}`:**"]
    for al in alerts[:8]:
        badge = "🔴" if al.severity == "critical" else "🟡"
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
        lines.append(f"\n[Open SLA Radar]({dashboard_url})")
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"SLA Radar Alert · {repo}"},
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
    reason: str = "",
) -> dict[str, Any]:
    """Build a concise Feishu notification card when a task is dispatched."""
    mention = (
        f'<at id="{feishu_open_id}"></at> (@{assignee_login})'
        if feishu_open_id
        else f"**@{assignee_login}**"
    )
    prefix = "PR" if kind == "pr" else "Issue"
    lines = [
        f"{mention} was assigned as **{role}** on **{repo} {prefix} #{number}**",
        f"**Title:** {title}",
        f"**Dispatched by:** @{assigned_by}",
    ]
    if reason:
        lines.append(f"**Note:** {reason}")
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"Task Dispatched · {prefix} #{number}",
            },
            "template": "indigo",
        },
        "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
    }


def build_feishu_personal_progress_card(
    repo: str,
    *,
    login: str,
    desk: MyDeskView,
    merged_deliverables: Sequence[str] = (),
    dashboard_url: str = "",
) -> dict[str, Any]:
    """Build a direct Feishu DM card with one member's active reviews, blockers, and progress."""
    lines: list[str] = [f"**@{login}** 在 `{repo}` 的实时任务进展与待办："]
    if desk.blocking_others:
        lines.append(f"\n**待你审阅 ({len(desk.blocking_others)}):**")
        for p in desk.blocking_others[:6]:
            overdue = " 🔴超时" if p.overdue else ""
            lines.append(
                f"- PR #{p.number} {p.title[:65]}（已等 {int(p.waiting_hours)}h{overdue}）"
            )
    if desk.my_prs_need_action:
        lines.append(
            f"\n**你的 PR 待处理 / CI 阻塞 ({len(desk.my_prs_need_action)}):**"
        )
        for p in desk.my_prs_need_action[:6]:
            lines.append(f"- PR #{p.number} {p.title[:65]}（状态: {p.court}）")
    if desk.ready_to_land:
        lines.append(f"\n**就绪待合入 ({len(desk.ready_to_land)}):**")
        for p in desk.ready_to_land[:4]:
            lines.append(f"- ✅ PR #{p.number} {p.title[:65]}")
    if merged_deliverables:
        lines.append("\n**名下已合入可结项任务:**")
        for title in merged_deliverables[:5]:
            lines.append(f"- 🎉 {title}")
    if len(lines) == 1:
        lines.append("\n✅ 当前名下无阻塞或待处理 PR。")
    if dashboard_url:
        lines.append(f"\n[前往项目管理中心]({dashboard_url})")
    has_urgent = any(p.overdue for p in desk.blocking_others) or any(
        p.court == "ci" for p in desk.my_prs_need_action
    )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"个人进展与待办提醒 · {repo}",
            },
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
