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

"""Repository Task Dispatch Center API:
- Team capacity, OOO, focus areas, and Feishu open_id management
- Ball-in-court pipeline, SLA Radar, smart assignee recommendations, and My Desk
- 1-click PR & Issue dispatch (with optional Feishu notification card)
- AI Sprint & Dispatch Plan trigger
- Feishu Digest & SLA alert configuration and push
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..domain.access import Grant
from ..domain.dispatch import (
    IssueAssignee,
    IssueRole,
    MemberDispatchProfile,
    build_digest_action_items,
    build_feishu_assignment_card,
    build_feishu_digest_card,
    build_feishu_sla_alert_card,
    category_reviewers_for,
    compute_dispatch_radar,
    compute_module_affinities,
    compute_my_desk,
    compute_pr_court,
    compute_team_workload,
    recommend_assignees,
    render_digest_markdown,
)
from ..domain.events import Event, EventKind
from ..domain.feishu_prefs import (
    allows_notification,
    feishu_user_prefs_key,
    parse_feishu_user_prefs,
)
from ..domain.mainlines import FocusRatio, reconcile_roadmap
from ..domain.records import AuditEntry, JobStatus, PrAssignee
from ..domain.review import ReviewState, classify_review_state
from ..domain.run_ci import has_failing_ci
from ..playbooks.classify import resolve_taxonomy
from ..playbooks.dispatch_plan import (
    load_digest_config,
    load_dispatch_plan,
    load_scrum_tracked_prs,
    save_digest_config,
    send_personal_digest_dms,
)
from ..playbooks.mainline_sync import load_alignments
from ..service import Service
from .api import (
    _repo,
    access_of,
    require_grant,
    require_propose,
    require_view,
    service_of,
    shows_gate,
)
from .auth import User, current_user
from .chat import check_agent
from .feishu_access import (
    can_see_feishu,
    invalidate_feishu_group_cache,
    is_protected_feishu_open_id_change,
    is_service_manager,
    require_feishu_access,
)
from .feishu_bot import sync_feishu_chat_members
from .mainlines import execute_feishu_feedback, pr_mainline_row

ACTIVE_JOBS = (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING)
NEEDS_REVIEW_STATES = {
    ReviewState.NEW_REVIEW,
    ReviewState.FOLLOWUP_REVIEW,
    ReviewState.APPROVED_NEW_COMMITS,
}


class MemberDispatchBody(BaseModel):
    weekly_review_cap: int = Field(default=6, ge=0, le=50)
    weekly_owner_cap: int = Field(default=4, ge=0, le=50)
    ooo_until: str | None = Field(default=None, max_length=20)
    ooo_note: str = Field(default="", max_length=200)
    focus_areas: list[str] = Field(default_factory=list, max_length=20)
    feishu_open_id: str = Field(default="", max_length=120)
    exclude_from_review: bool = False
    exclude_reason: str = Field(default="", max_length=120)


class DispatchAssignItem(BaseModel):
    kind: Literal["pr", "issue"]
    number: int
    login: str = Field(min_length=1, max_length=64)
    role: Literal["owner", "reviewer", "triager"] = "reviewer"
    reason: str = Field(default="", max_length=300)


class DispatchAssignBody(BaseModel):
    items: list[DispatchAssignItem] = Field(min_length=1, max_length=50)
    notify_feishu: bool = False


class DispatchPlanBody(BaseModel):
    agent: str | None = None


class DigestConfigBody(BaseModel):
    enabled: bool = Field(
        default=False, description="Enable scheduled Feishu digest for this repository"
    )
    chat_id: str = Field(
        default="", max_length=120, description="Optional Feishu group chat_id (oc_...)"
    )
    cadence: Literal["daily", "weekly"] = "daily"
    alert_on_sla: bool = False
    dm_reminders: bool = Field(
        default=True, description="Send personal review reminder DMs with digests"
    )
    ci_dm_alerts: bool = Field(
        default=True,
        description="Enable proactive Feishu CI & merge-schedule alerts for this repository (set false to mute all repo CI/merge alerts)",
    )
    ci_group_alerts: bool = Field(
        default=True,
        description="Also push proactive CI & merge-schedule alerts to the Feishu group chat",
    )
    language: Literal["zh", "en"] = "zh"
    reply_language: Literal["auto", "zh", "en"] = "auto"


class SendDigestBody(BaseModel):
    kind: Literal["digest", "sla"] = "digest"
    chat_id: str | None = None


class SyncFeishuMembersBody(BaseModel):
    chat_id: str = Field(default="", max_length=120)


async def _gather_dispatch_state(
    service: Service, repo: str, user_login: str
) -> dict[str, Any]:
    """Assemble full live dispatch, workload, radar, My Desk, and digest context."""
    now = service.a.clock.now()
    profile = await service.profiles.active(repo)
    roadmap = await service.knowledge.mainlines(repo)
    open_prs = await service.store.list_snapshots(repo, open_only=True)
    all_prs = await service.store.list_snapshots(repo, open_only=False)
    open_issues = await service.store.list_issue_snapshots(repo, open_only=True)
    pr_assignees = await service.store.list_assignees(repo)
    issue_assignees = await service.store.list_issue_assignees(repo)
    dispatch_profiles = await service.store.list_member_dispatch(repo)
    aliases = await service.store.list_aliases()
    alignments = await load_alignments(service.store, repo)
    cls_map = {c.number: c for c in await service.store.list_pr_classifications(repo)}
    pr_evals = {e.number: e for e in await service.store.list_evaluations(repo)}
    issue_evals = {
        e.number: e for e in await service.store.list_issue_evaluations(repo)
    }
    taxonomy, _ = await resolve_taxonomy(service.knowledge, service.store, repo)
    gov_loaded = await service.governance.load(repo)
    governance = gov_loaded.governance if gov_loaded else None

    by_pr: dict[int, list[PrAssignee]] = {}
    for a in pr_assignees:
        by_pr.setdefault(a.number, []).append(a)

    ids = service.info.identities | (
        set(profile.people.review_identities) if profile else set()
    )
    own = await service.posted_as_people(repo)
    courts = {}
    court_counts = {"triage": 0, "reviewer": 0, "author": 0, "ci": 0, "merge": 0}
    needs_review_nums: set[int] = set()
    failing_ci_nums: set[int] = set()
    for pr in open_prs:
        rstate = (
            classify_review_state(
                pr,
                ids,
                profile.comments.legacy_markers,
                profile.scope.include_drafts,
                own_actions=own,
            ).state
            if profile
            else ReviewState.NEW_REVIEW
        )
        if rstate in NEEDS_REVIEW_STATES:
            needs_review_nums.add(pr.number)
        ci_fail = has_failing_ci(pr, profile)
        if ci_fail:
            failing_ci_nums.add(pr.number)
        ev = pr_evals.get(pr.number)
        match = alignments.get(pr.number)
        st = compute_pr_court(
            pr,
            rstate,
            by_pr.get(pr.number, []),
            tier=ev.tier if ev else None,
            critical_path=bool(match and match.alignment == "critical_path"),
            ci_failed=ci_fail,
            now=now,
        )
        courts[pr.number] = st
        court_counts[st.court] = court_counts.get(st.court, 0) + 1

    reconciled = (
        reconcile_roadmap(
            roadmap,
            open_prs,
            all_prs=all_prs,
            open_issues=open_issues,
            classifications=cls_map,
            alignments=alignments,
            needs_review_nums=needs_review_nums,
            failing_ci_nums=failing_ci_nums,
        )
        if roadmap is not None
        else None
    )
    workloads = compute_team_workload(
        governance=governance,
        dispatch_profiles=dispatch_profiles,
        pr_assignees=pr_assignees,
        issue_assignees=issue_assignees,
        open_pr_nums={p.number for p in open_prs},
        open_issue_nums={i.number for i in open_issues},
        courts=courts,
        aliases=aliases,
        now=now,
    )

    ml_by_id = {m.id: m for m in roadmap.mainlines} if roadmap else {}
    digest_cfg = await load_digest_config(service.store, repo)
    lang = str(digest_cfg.get("language") or "zh")
    affinity = compute_module_affinities(
        all_prs, pr_assignees=pr_assignees, classifications=cls_map, now=now
    )
    pr_sugs = {}
    for pr in open_prs:
        match = alignments.get(pr.number)
        ml_owner = (
            ml_by_id[match.mainline_id].owner
            if match and match.mainline_id in ml_by_id
            else None
        )
        cls = cls_map.get(pr.number)
        pr_sugs[pr.number] = recommend_assignees(
            title=pr.title,
            paths=[f.path for f in pr.files],
            workloads=workloads,
            category_reviewers=category_reviewers_for(taxonomy, cls),
            mainline_owner=ml_owner,
            exclude_logins={pr.author} | {a.login for a in by_pr.get(pr.number, [])},
            affinity=affinity,
            category_id=cls.effective_category if cls else None,
            language=lang,
        )

    iss_by_num: dict[int, list[IssueAssignee]] = {}
    for a in issue_assignees:
        iss_by_num.setdefault(a.number, []).append(a)
    iss_sugs = {
        iss.number: recommend_assignees(
            title=iss.title,
            paths=[],
            workloads=workloads,
            exclude_logins={iss.author}
            | {a.login for a in iss_by_num.get(iss.number, [])},
            language=lang,
        )
        for iss in open_issues
    }

    sla_alerts = compute_dispatch_radar(
        repo=repo,
        open_prs=open_prs,
        courts=courts,
        pr_evals=pr_evals,
        pr_alignments=alignments,
        roadmap=roadmap,
        open_issues=open_issues,
        issue_evals=issue_evals,
        issue_assignees=issue_assignees,
        pr_suggestions=pr_sugs,
        issue_suggestions=iss_sugs,
        now=now,
    )

    my_desk = compute_my_desk(
        login=user_login,
        open_prs=open_prs,
        courts=courts,
        pr_assignees=pr_assignees,
        pr_evals=pr_evals,
        pr_alignments=alignments,
        roadmap=roadmap,
        reconciliation=reconciled,
        open_issues=open_issues,
        issue_assignees=issue_assignees,
        issue_evals=issue_evals,
        workloads=workloads,
    )

    unstaffed_prs: list[dict[str, Any]] = []
    assigned_prs: list[dict[str, Any]] = []
    for pr in open_prs:
        st = courts[pr.number]
        ev = pr_evals.get(pr.number)
        cls = cls_map.get(pr.number)
        ml_row = pr_mainline_row(
            pr.number,
            roadmap,
            alignments,
            category_id=cls.effective_category if cls else None,
            topic_id=cls.effective_topic if cls else None,
        )
        pas = by_pr.get(pr.number, [])
        age_hours = (
            round(max(0.0, (now - pr.created_at).total_seconds() / 3600.0), 1)
            if pr.created_at
            else st.waiting_hours
        )
        row = {
            "number": pr.number,
            "title": pr.title,
            "author": pr.author,
            "url": pr.url,
            "is_draft": pr.is_draft,
            "tier": ev.tier if ev else None,
            "court": st.court,
            "waiting_hours": st.waiting_hours,
            "age_hours": age_hours,
            "created_at": pr.created_at.isoformat() if pr.created_at else None,
            "updated_at": pr.updated_at.isoformat() if pr.updated_at else None,
            "overdue": st.overdue,
            "ci_failing": pr.number in failing_ci_nums,
            "category_label": taxonomy.label_for(cls.effective_category)
            if (taxonomy and cls)
            else None,
            "mainline": ml_row,
            "suggestions": [s.model_dump(mode="json") for s in pr_sugs[pr.number]],
        }
        if pas:
            assigned_prs.append(
                {
                    **row,
                    "assignees": [
                        {
                            "login": a.login,
                            "role": a.role,
                            "kind": a.kind,
                            "by": a.by,
                            "at": a.at.isoformat(),
                        }
                        for a in pas
                    ],
                }
            )
        elif not pr.is_draft:
            unstaffed_prs.append(row)
    tier_rank = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    unstaffed_prs.sort(
        key=lambda x: (
            0
            if (x["mainline"] and x["mainline"]["alignment"] == "critical_path")
            else 1,
            tier_rank.get(x["tier"] or "", 4),
            -x["waiting_hours"],
        )
    )
    assigned_prs.sort(
        key=lambda x: (
            0 if x["overdue"] else 1,
            0
            if (x["mainline"] and x["mainline"]["alignment"] == "critical_path")
            else 1,
            tier_rank.get(x["tier"] or "", 4),
            -x["waiting_hours"],
        )
    )

    unowned_issues: list[dict[str, Any]] = []
    for iss in open_issues:
        if iss_by_num.get(iss.number):
            continue
        iev = issue_evals.get(iss.number)
        if (
            iev is not None
            and iev.tier not in ("P0", "P1")
            and iev.effective_category != "tracking"
        ):
            continue
        unowned_issues.append(
            {
                "number": iss.number,
                "title": iss.title,
                "author": iss.author,
                "url": iss.url,
                "tier": iev.tier if iev else None,
                "category": iev.effective_category if iev else "feature",
                "suggestions": [
                    s.model_dump(mode="json") for s in iss_sugs[iss.number]
                ],
            }
        )
    unowned_issues.sort(key=lambda x: (tier_rank.get(x["tier"] or "", 4), -x["number"]))

    focus = (
        reconciled.focus_ratio
        if reconciled
        else FocusRatio(off_track=len(open_prs), total_open=len(open_prs))
    )
    gaps_count = (
        sum(1 for p in reconciled.deliverable_progress.values() if p.stage == "gap")
        if reconciled
        else 0
    )
    feishu_ids = {
        p.login: p.feishu_open_id
        for p in dispatch_profiles
        if (p.feishu_open_id or "").strip()
    }
    base_url = str(getattr(service.settings, "base_url", "") or "").rstrip("/")
    tracked_prs = await load_scrum_tracked_prs(service.store, repo, roadmap, open_prs)
    action_items, suggestions = build_digest_action_items(
        open_prs=open_prs,
        courts=courts,
        pr_suggestions=pr_sugs,
        workloads=workloads,
        feishu_ids=feishu_ids,
        language=lang,
        base_url=base_url,
        repo=repo,
        tracked_prs=tracked_prs,
        pr_alignments=alignments,
        pr_evals=pr_evals,
        now=now,
    )
    digest_preview = render_digest_markdown(
        repo,
        focus_ratio=focus,
        summaries=reconciled.summaries if reconciled else [],
        court_counts=court_counts,
        sla_alerts=sla_alerts,
        gaps_count=gaps_count,
        action_items=action_items,
        suggestions=suggestions,
        language=lang,
    )
    return {
        "profile": profile,
        "roadmap": roadmap,
        "reconciled": reconciled,
        "focus_ratio": focus,
        "gaps_count": gaps_count,
        "workloads": workloads,
        "court_counts": court_counts,
        "unstaffed_prs": unstaffed_prs,
        "assigned_prs": assigned_prs,
        "unowned_issues": unowned_issues,
        "sla_alerts": sla_alerts,
        "my_desk": my_desk,
        "digest_preview": digest_preview,
        "action_items": action_items,
        "suggestions": suggestions,
        "open_prs": open_prs,
        "open_issues": open_issues,
        "pr_assignees": pr_assignees,
        "issue_assignees": issue_assignees,
        "courts": courts,
        "pr_evals": pr_evals,
        "issue_evals": issue_evals,
        "dispatch_profiles": dispatch_profiles,
        "language": lang,
    }


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.get("/repos/{repo:path}/dispatch")
    async def get_dispatch_view(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        feishu_ok = await can_see_feishu(service, user, repo)
        st = await _gather_dispatch_state(service, repo, user.login)
        profile = st["profile"]
        gate = await shows_gate(service, user, repo, profile) if profile else None
        acc = await access_of(service, user, repo)
        sprint_plan = (
            await load_dispatch_plan(service.store, repo) if feishu_ok else None
        )
        digest_config = (
            await load_digest_config(service.store, repo) if feishu_ok else {}
        )
        feishu_st = (
            await service.a.feishu.status()
            if (feishu_ok and service.a.feishu is not None)
            else {"app_configured": False, "webhook_configured": False}
        )
        active_jobs = await service.store.list_jobs(
            list(ACTIVE_JOBS), repo=repo, playbooks=["dispatch_plan"], limit=5
        )
        active_job = (
            {
                "id": active_jobs[0].id,
                "status": active_jobs[0].status,
                "updated_at": active_jobs[0].updated_at.isoformat(),
            }
            if active_jobs
            else None
        )
        workloads = [w.model_dump(mode="json") for w in st["workloads"]]
        unstaffed_prs = st["unstaffed_prs"]
        assigned_prs = st["assigned_prs"]
        my_desk = st["my_desk"].model_dump(mode="json")
        if not feishu_ok:
            for w in workloads:
                w["feishu_open_id"] = ""
            unstaffed_prs = [{**p, "mainline": None} for p in unstaffed_prs]
            assigned_prs = [{**p, "mainline": None} for p in assigned_prs]
            for bucket in (
                "my_reviews",
                "my_owned_prs",
                "my_issues",
                "recommended_for_me",
            ):
                if isinstance(my_desk.get(bucket), list):
                    my_desk[bucket] = [
                        {**item, "mainline_title": ""}
                        if isinstance(item, dict)
                        else item
                        for item in my_desk[bucket]
                    ]
        return {
            "repo": repo,
            "workloads": workloads,
            "court_counts": st["court_counts"],
            "unstaffed_prs": unstaffed_prs,
            "assigned_prs": assigned_prs,
            "unowned_issues": st["unowned_issues"],
            "sla_alerts": [a.model_dump(mode="json") for a in st["sla_alerts"]],
            "my_desk": my_desk,
            "sprint_plan": sprint_plan,
            "digest_config": digest_config,
            "digest_preview": st["digest_preview"] if feishu_ok else "",
            "feishu_configured": (
                bool(
                    feishu_st.get("app_configured")
                    or feishu_st.get("webhook_configured")
                )
                if feishu_ok
                else False
            ),
            "can_assign": Grant.PR_ASSIGN in acc.grants,
            "can_configure": bool(gate and gate.allowed),
            "active_job": active_job,
        }

    @r.put("/repos/{repo:path}/dispatch/members/{login}")
    async def update_member_dispatch(
        request: Request,
        repo: str,
        login: str,
        body: MemberDispatchBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        is_self = user.login.lower() == login.lower()
        if is_self:
            await require_propose(service, user, repo)
        else:
            profile = await service.profiles.active(repo)
            if profile is None:
                raise HTTPException(404, f"{repo} has no active profile yet")
            decision = await service.gate.check(repo, user.login, profile, person=True)
            if not decision.allowed:
                raise HTTPException(403, decision.reason)

        manager = await is_service_manager(service, user.login)
        existing_oids = {
            p.feishu_open_id.strip()
            for p in await service.store.list_member_dispatch(repo)
            if p.login.lower() == login.lower() and p.feishu_open_id
        }
        if not manager and is_protected_feishu_open_id_change(
            body.feishu_open_id, existing_oids
        ):
            raise HTTPException(
                403,
                "only the service owner, a service admin, or the Feishu bot verification flow may bind a Feishu open_id (ou_...)",
            )
        feishu_val = body.feishu_open_id.strip()
        if not feishu_val and not await can_see_feishu(service, user, repo):
            # Preserve hidden existing open_id when a non-Feishu caller edits OOO/capacity.
            feishu_val = next(iter(existing_oids), "")

        prof = MemberDispatchProfile(
            repo=repo,
            login=login.strip(),
            weekly_review_cap=body.weekly_review_cap,
            weekly_owner_cap=body.weekly_owner_cap,
            ooo_until=(body.ooo_until or "").strip() or None,
            ooo_note=body.ooo_note.strip(),
            focus_areas=[a.strip() for a in body.focus_areas if a.strip()],
            feishu_open_id=feishu_val,
            exclude_from_review=body.exclude_from_review,
            exclude_reason=body.exclude_reason.strip(),
            updated_by=user.login,
            updated_at=service.a.clock.now(),
        )
        await service.store.save_member_dispatch(prof)
        if manager:
            invalidate_feishu_group_cache(service.store)
        await service.store.add_audit(
            AuditEntry(
                kind="dispatch",
                repo=repo,
                actor=user.login,
                summary=f"updated dispatch profile for @{prof.login}",
                data={"login": prof.login, "ooo_until": prof.ooo_until},
            )
        )
        return {"profile": prof.model_dump(mode="json")}

    @r.post("/repos/{repo:path}/dispatch/assign")
    async def dispatch_assign(
        request: Request,
        repo: str,
        body: DispatchAssignBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        assigning_others = any(
            item.login.lower() != user.login.lower() for item in body.items
        )
        if assigning_others:
            await require_grant(
                service, user, repo, Grant.PR_ASSIGN, "assign PRs and issues to others"
            )

        feishu_ok = await can_see_feishu(service, user, repo)
        notify_feishu = bool(body.notify_feishu and feishu_ok)
        now = service.a.clock.now()
        profiles_by_low = {
            p.login.lower(): p for p in await service.store.list_member_dispatch(repo)
        }
        digest_cfg = await load_digest_config(service.store, repo)
        chat_id = str(digest_cfg.get("chat_id") or "").strip() or None
        lang = str(digest_cfg.get("language") or "zh")
        applied = 0
        feishu_sent = 0

        for item in body.items:
            login = item.login.strip()
            is_self = login.lower() == user.login.lower()
            kind_str: Literal["claimed", "assigned"] = (
                "claimed" if is_self else "assigned"
            )
            title = f"#{item.number}"
            if item.kind == "pr":
                pr_role: Literal["owner", "reviewer"] = (
                    "owner" if item.role == "owner" else "reviewer"
                )
                await service.store.add_assignee(
                    PrAssignee(
                        repo=repo,
                        number=item.number,
                        login=login,
                        role=pr_role,
                        kind=kind_str,
                        by=user.login,
                        at=now,
                    )
                )
                snap = await service.store.get_snapshot(repo, item.number)
                if snap is not None:
                    title = snap.title
                applied += 1
            else:
                iss_role: IssueRole = "triager" if item.role == "triager" else "owner"
                await service.store.add_issue_assignee(
                    IssueAssignee(
                        repo=repo,
                        number=item.number,
                        login=login,
                        role=iss_role,
                        kind=kind_str,
                        by=user.login,
                        at=now,
                    )
                )
                isnap = await service.store.get_issue_snapshot(repo, item.number)
                if isnap is not None:
                    title = isnap.title
                applied += 1

            if notify_feishu and service.a.feishu is not None:
                prof = profiles_by_low.get(login.lower())
                by_prof = profiles_by_low.get(user.login.lower())
                b_url = str(getattr(service.settings, "base_url", "") or "").rstrip("/")
                item_url = (
                    f"{b_url}/{'pr' if item.kind == 'pr' else 'issues'}/{repo}/{item.number}"
                    if b_url
                    else ""
                )
                card = build_feishu_assignment_card(
                    repo,
                    kind=item.kind,
                    number=item.number,
                    title=title,
                    role=item.role,
                    assignee_login=login,
                    assigned_by=user.login,
                    feishu_open_id=prof.feishu_open_id if prof else "",
                    assigned_by_open_id=by_prof.feishu_open_id if by_prof else "",
                    reason=item.reason,
                    dashboard_url=item_url,
                    language=lang,
                )
                sent_one = False
                if prof and prof.feishu_open_id:
                    u_prefs = parse_feishu_user_prefs(
                        await service.store.get_state(feishu_user_prefs_key(login))
                    )
                    if allows_notification(u_prefs, "assign"):
                        try:
                            if await service.a.feishu.send_user_card(
                                prof.feishu_open_id, card
                            ):
                                sent_one = True
                        except Exception:
                            pass
                try:
                    if await service.a.feishu.send_card(card, chat_id=chat_id):
                        sent_one = True
                except Exception:
                    pass
                if sent_one:
                    feishu_sent += 1

        # Best-effort: refresh any connected Feishu PR Assignment doc with write_back enabled
        docs_refreshed = 0
        if applied > 0 and feishu_ok and service.a.feishu is not None:
            roadmap = await service.knowledge.mainlines(repo)
            if roadmap is not None:
                assign_doc_ids = [
                    s.id
                    for s in roadmap.sources
                    if s.enabled
                    and s.write_back
                    and "assignment" in s.effective_signals()
                ]
                if assign_doc_ids:
                    try:
                        wb_res = await execute_feishu_feedback(
                            service,
                            repo,
                            write_docs=True,
                            notify_users=False,
                            notify_group=False,
                            source_ids=assign_doc_ids,
                        )
                        docs_refreshed = len(wb_res.get("docs_updated") or [])
                    except Exception:
                        pass

        await service.store.add_audit(
            AuditEntry(
                kind="dispatch",
                repo=repo,
                actor=user.login,
                summary=f"dispatched {applied} task(s) in {repo}",
                data={
                    "count": applied,
                    "feishu_sent": feishu_sent,
                    "docs_refreshed": docs_refreshed,
                },
            )
        )
        return {
            "assigned": applied,
            "feishu_sent": feishu_sent,
            "docs_refreshed": docs_refreshed,
        }

    @r.delete("/repos/{repo:path}/dispatch/issues/{number:int}/assignees/{login}")
    async def remove_issue_assignee_route(
        request: Request,
        repo: str,
        number: int,
        login: str,
        role: IssueRole = "owner",
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        if login.lower() != user.login.lower():
            await require_grant(
                service, user, repo, Grant.PR_ASSIGN, "remove issue assignees"
            )
        removed = await service.store.remove_issue_assignee(repo, number, login, role)
        return {"removed": removed}

    @r.post("/repos/{repo:path}/dispatch/plan")
    async def trigger_dispatch_plan(
        request: Request,
        repo: str,
        body: DispatchPlanBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_grant(
            service, user, repo, Grant.SCORE, "generate weekly sprint & dispatch plan"
        )
        await require_feishu_access(service, user, repo)
        chosen = body.agent.strip() if body.agent and body.agent.strip() else None
        if chosen:
            check_agent(service, chosen)
        ev = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            source=f"dashboard:{user.login}",
            payload={"command": "dispatch_plan", "by": user.login, "agent": chosen},
        )
        await service.bus.publish(ev)
        return {"run": "plan", "event": ev.id, "agent": chosen}

    @r.put("/repos/{repo:path}/dispatch/digest-config")
    async def update_digest_config(
        request: Request,
        repo: str,
        body: DigestConfigBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Update per-repository Feishu digest and proactive CI/merge notification settings (unset fields are preserved)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        decision = await service.gate.check(repo, user.login, profile, person=True)
        if not decision.allowed:
            raise HTTPException(403, decision.reason)
        prev = await load_digest_config(service.store, repo)
        fields = body.model_fields_set
        cfg = {
            "enabled": body.enabled if "enabled" in fields else prev["enabled"],
            "chat_id": (
                body.chat_id.strip() if "chat_id" in fields else prev["chat_id"]
            ),
            "cadence": body.cadence if "cadence" in fields else prev["cadence"],
            "alert_on_sla": (
                body.alert_on_sla if "alert_on_sla" in fields else prev["alert_on_sla"]
            ),
            "dm_reminders": (
                body.dm_reminders if "dm_reminders" in fields else prev["dm_reminders"]
            ),
            "ci_dm_alerts": (
                body.ci_dm_alerts if "ci_dm_alerts" in fields else prev["ci_dm_alerts"]
            ),
            "ci_group_alerts": (
                body.ci_group_alerts
                if "ci_group_alerts" in fields
                else prev["ci_group_alerts"]
            ),
            "language": body.language if "language" in fields else prev["language"],
            "reply_language": (
                body.reply_language
                if "reply_language" in fields
                else prev["reply_language"]
            ),
            "last_sent_at": prev.get("last_sent_at"),
        }
        await save_digest_config(service.store, repo, cfg)
        invalidate_feishu_group_cache(service.store)
        await service.store.add_audit(
            AuditEntry(
                kind="dispatch",
                repo=repo,
                actor=user.login,
                summary=f"updated Feishu digest config ({'enabled' if cfg['enabled'] else 'disabled'})",
                data={
                    "cadence": cfg["cadence"],
                    "enabled": cfg["enabled"],
                    "ci_dm_alerts": cfg["ci_dm_alerts"],
                    "ci_group_alerts": cfg["ci_group_alerts"],
                },
            )
        )
        return {"digest_config": cfg}

    @r.post("/repos/{repo:path}/dispatch/send-digest")
    async def send_digest_now(
        request: Request,
        repo: str,
        body: SendDigestBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_grant(
            service, user, repo, Grant.PR_ASSIGN, "send Feishu task center digest"
        )
        await require_feishu_access(service, user, repo)
        if service.a.feishu is None:
            raise HTTPException(409, "Feishu adapter is not enabled on this host")
        st = await _gather_dispatch_state(service, repo, user.login)
        cfg = await load_digest_config(service.store, repo)
        chat_id = (body.chat_id or cfg.get("chat_id") or "").strip() or None
        lang = str(cfg.get("language") or "zh")

        dms_sent = 0
        base_url = (service.settings.base_url or "").rstrip("/")
        dash_url = f"{base_url}/roadmap?repo={repo}&tab=dispatch" if base_url else ""
        if body.kind == "sla":
            if not st["sla_alerts"]:
                return {
                    "sent": False,
                    "dms_sent": 0,
                    "items_count": 0,
                    "detail": "No active SLA alerts",
                }
            card = build_feishu_sla_alert_card(
                repo, st["sla_alerts"], dashboard_url=dash_url, language=lang
            )
            count = len(st["sla_alerts"])
        else:
            card = build_feishu_digest_card(
                repo,
                focus_ratio=st["focus_ratio"],
                summaries=st["reconciled"].summaries if st["reconciled"] else [],
                court_counts=st["court_counts"],
                sla_alerts=st["sla_alerts"],
                gaps_count=st["gaps_count"],
                action_items=st["action_items"],
                suggestions=st["suggestions"],
                dashboard_url=dash_url,
                language=lang,
            )
            count = len(st["action_items"]) or len(st["sla_alerts"])

        sent = await service.a.feishu.send_card(card, chat_id=chat_id)
        if body.kind == "digest" and cfg.get("dm_reminders", True):
            dms_sent = await send_personal_digest_dms(
                service.a.feishu,
                store=service.store,
                repo=repo,
                open_prs=st["open_prs"],
                open_issues=st["open_issues"],
                pr_assignees=st["pr_assignees"],
                issue_assignees=st["issue_assignees"],
                courts=st["courts"],
                pr_evals=st["pr_evals"],
                issue_evals=st["issue_evals"],
                workloads=st["workloads"],
                dispatch_profiles=st["dispatch_profiles"],
                dashboard_url=dash_url,
                language=lang,
                now=service.a.clock.now(),
            )
        if sent or dms_sent:
            cfg["last_sent_at"] = service.a.clock.now().isoformat()
            await save_digest_config(service.store, repo, cfg)
            await service.store.add_audit(
                AuditEntry(
                    kind="dispatch",
                    repo=repo,
                    actor=user.login,
                    summary=f"sent Feishu {body.kind} card for {repo} (dms={dms_sent})",
                    data={"kind": body.kind, "items": count, "dms_sent": dms_sent},
                )
            )
        return {"sent": sent, "dms_sent": dms_sent, "items_count": count}

    @r.post("/repos/{repo:path}/dispatch/feishu-sync-members")
    async def feishu_sync_members(
        request: Request,
        repo: str,
        body: SyncFeishuMembersBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Auto-match recognizable Feishu group members to repository GitHub logins."""
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        decision = await service.gate.check(repo, user.login, profile, person=True)
        if not decision.allowed:
            raise HTTPException(403, decision.reason)
        if service.a.feishu is None:
            raise HTTPException(409, "Feishu adapter is not enabled on this host")
        cfg = await load_digest_config(service.store, repo)
        chat_id = (body.chat_id or cfg.get("chat_id") or "").strip()
        if not chat_id:
            raise HTTPException(
                400,
                "Configure a Feishu group chat_id first (e.g. oc_...) to sync group members.",
            )
        return await sync_feishu_chat_members(service, repo, chat_id, actor=user.login)

    return r
