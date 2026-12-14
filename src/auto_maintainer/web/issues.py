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

"""Issues management, priority triage, one-click verification, and reply drafting."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..domain.access import Grant
from ..domain.actions import (
    ActionKind,
    IssueCommentPayload,
    IssueEditPayload,
    ProposalState,
    make_action,
)
from ..domain.events import Event, EventKind
from ..domain.ids import new_id
from ..domain.issue_tasks import (
    CommentTriage,
    ResolvedComment,
    TaskUpdateOp,
    TrackingBoard,
    apply_task_updates,
    comment_triage_key,
    extract_pr_refs,
    load_comment_triages,
    load_resolved_comments,
    parse_tracking_issue,
    resolved_comments_key,
)
from ..domain.issues import (
    BASE_CATEGORY_SCORES,
    ISSUE_CATEGORIES,
    ISSUE_TIER_ORDER,
    IssueCategory,
    IssueDiagnosis,
    IssueEvaluation,
    heuristic_issue_evaluation,
    is_tracking_issue,
    issue_priority_key,
    recompute_issue_priority,
)
from ..domain.markers import parse_markers
from ..domain.records import AuditEntry, JobStatus
from ..domain.snapshot import IssueSnapshot, LinkedPr
from ..playbooks.issue_evaluate import issue_haystack
from ..service import Service
from .api import (
    repo_param,
    require_grant,
    require_view,
    service_of,
    visible_repos,
)
from .auth import User, current_user
from .chat import check_agent

log = logging.getLogger(__name__)
MAX_ISSUE_BATCH = 100
ACTIVE_JOBS = [JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING]


class IssueEvaluateBody(BaseModel):
    repo: str
    numbers: list[int] | None = None
    agent: str | None = None


class IssueDiagnoseBody(BaseModel):
    agent: str | None = None
    instructions: str = Field(default="", max_length=2000)


class IssueOverrideBody(BaseModel):
    tier: str | None = None
    category: IssueCategory | None = None
    manual_boost: float | None = Field(default=None, ge=-50.0, le=50.0)
    reason: str = Field(default="", max_length=500)


class IssueDraftBody(BaseModel):
    body: str = Field(min_length=1, max_length=32_000)


class TaskPreviewBody(BaseModel):
    operations: list[TaskUpdateOp] = Field(default_factory=list, max_length=100)


class TaskApplyBody(BaseModel):
    operations: list[TaskUpdateOp] = Field(default_factory=list, max_length=100)
    custom_body: str | None = Field(default=None, max_length=65_536)
    reply_body: str = Field(default="", max_length=32_000)


class CommentReplyBody(BaseModel):
    agent: str | None = None
    instructions: str = Field(default="", max_length=2000)
    task_id: str | None = None


class CommentResolveBody(BaseModel):
    comment_ids: list[int] = Field(min_length=1, max_length=200)
    resolved: bool = True


class CommentTriageBody(BaseModel):
    comment_ids: list[int] | None = Field(default=None, max_length=200)
    agent: str | None = None
    force: bool = False


class TaskNudgeDraftBody(BaseModel):
    kind: Literal["congrats", "stale", "welcome"]
    task_title: str = Field(min_length=1, max_length=200)
    assignee: str = Field(min_length=1, max_length=100)
    prs: list[str] = Field(default_factory=list, max_length=10)
    days_inactive: int | None = None
    scope: str = Field(default="", max_length=120)


ISSUE_ACTION_KINDS = (
    ActionKind.ISSUE_COMMENT,
    ActionKind.ISSUE_LABEL,
    ActionKind.ISSUE_EDIT,
)


async def _extra_prs_for_issue(
    service: Service, issue: IssueSnapshot
) -> list[LinkedPr]:
    """Resolve PR snapshots already stored locally for any PRs mentioned in the
    issue body or comments, so same-repo and monitored companion-repo PRs show
    live status without extra forge requests."""
    known = {pr.repo for pr in issue.linked_prs} | {issue.repo}
    text = "\n".join([issue.body or "", *(c.body for c in issue.comments if c.body)])
    refs = extract_pr_refs(
        text, issue.repo, issue_number=issue.number, known_repos=known
    )
    out: list[LinkedPr] = []
    seen: set[tuple[str, int]] = set()
    for r, n in refs[:40]:
        key = (r.lower(), n)
        if key in seen:
            continue
        seen.add(key)
        snap = await service.store.get_snapshot(r, n)
        if snap is None:
            continue
        out.append(
            LinkedPr(
                repo=snap.repo,
                number=snap.number,
                title=snap.title,
                state=snap.state.value.upper(),
                is_draft=snap.is_draft,
                author=snap.author,
                url=snap.url or f"https://github.com/{snap.repo}/pull/{snap.number}",
                updated_at=snap.updated_at,
                merged_at=getattr(snap, "merged_at", None),
            )
        )
    return out


async def _build_tracking_board(
    service: Service,
    issue: IssueSnapshot,
    ev: IssueEvaluation,
    *,
    include_local_prs: bool = True,
    resolved: dict[int, ResolvedComment] | None = None,
    triages: dict[int, CommentTriage] | None = None,
) -> TrackingBoard | None:
    if ev.effective_category != "tracking" and not is_tracking_issue(issue):
        return None
    maintainers: set[str] = set()
    if issue.author:
        maintainers.add(issue.author)
    maintainers.update(service.info.identities)
    try:
        loaded = await service.governance.load(issue.repo)
        if not loaded.error and loaded.stored:
            active_roles = {
                r.id for r in loaded.governance.roles if r.maintains or r.level > 0
            }
            for member in loaded.governance.members:
                if member.role in active_roles:
                    maintainers.add(member.login)
    except Exception:
        pass
    try:
        profile = await service.profiles.active(issue.repo)
        if profile is not None:
            maintainers.update(profile.people.team)
            maintainers.update(profile.people.review_identities)
    except Exception:
        pass
    extra_prs = await _extra_prs_for_issue(service, issue) if include_local_prs else []
    if resolved is None:
        resolved = load_resolved_comments(
            await service.store.get_state(
                resolved_comments_key(issue.repo, issue.number)
            )
        )
    if triages is None:
        triages = load_comment_triages(
            await service.store.get_state(comment_triage_key(issue.repo, issue.number))
        )
    return parse_tracking_issue(
        issue,
        maintainers=maintainers,
        extra_prs=extra_prs,
        resolved=resolved,
        triages=triages,
        now=service.a.clock.now(),
    )


async def sync_repo_issues(service: Service, repo: str) -> list[IssueSnapshot]:
    """Fetch open issues from the forge, save snapshots, mark vanished issues closed,
    and ensure each open issue has at least a baseline heuristic evaluation."""
    fresh = await service.poller.poll_issues(repo)
    profile = await service.profiles.active(repo)
    goals = (
        await service.knowledge.stage_goals(repo, profile)
        if profile is not None
        else []
    )
    existing_evals = {
        e.number: e for e in await service.store.list_issue_evaluations(repo)
    }
    now = service.a.clock.now()
    for issue in fresh:
        ev = existing_evals.get(issue.number)
        if ev is None:
            ev = heuristic_issue_evaluation(issue, goals, now)
            await service.store.save_issue_evaluation(ev)
        elif ev.evaluated_by == "heuristic" and ev.category_override is None:
            refreshed = heuristic_issue_evaluation(issue, goals, now).model_copy(
                update={
                    "tier_override": ev.tier_override,
                    "override_reason": ev.override_reason,
                    "override_by": ev.override_by,
                    "override_at": ev.override_at,
                    "manual_boost": ev.manual_boost,
                }
            )
            refreshed = recompute_issue_priority(
                refreshed, goals, issue_haystack(issue, refreshed), now
            )
            await service.store.save_issue_evaluation(refreshed)
    return fresh


def _serialize_row(
    issue: IssueSnapshot,
    ev: IssueEvaluation,
    diag: IssueDiagnosis | None,
    pending_drafts: int,
    active_job: dict[str, Any] | None,
    tracking_summary: dict[str, Any] | None = None,
    service_assignees: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "repo": issue.repo,
        "number": issue.number,
        "title": issue.title,
        "author": issue.author,
        "state": issue.state,
        "labels": issue.labels,
        "assignees": issue.assignees,
        "service_assignees": service_assignees or [],
        "created_at": issue.created_at.isoformat() if issue.created_at else None,
        "updated_at": issue.updated_at.isoformat() if issue.updated_at else None,
        "url": issue.url,
        "comments_count": issue.comments_count or len(issue.comments),
        "category": ev.effective_category,
        "detected_category": ev.category,
        "category_override": ev.category_override,
        "base_category": ev.base_category,
        "dimension_score": ev.dimension_score,
        "tier": ev.tier,
        "tier_override": ev.tier_override,
        "total": ev.total,
        "summary": ev.summary,
        "rationale": ev.rationale,
        "evaluated_by": ev.evaluated_by,
        "evaluated_at": ev.evaluated_at.isoformat() if ev.evaluated_at else None,
        "diagnosis": (
            {
                "verdict": diag.verdict,
                "confidence": diag.confidence,
                "summary": diag.summary,
                "diagnosed_at": diag.diagnosed_at.isoformat(),
                "action_id": diag.action_id,
            }
            if diag is not None
            else None
        ),
        "pending_drafts": pending_drafts,
        "active_job": active_job,
        "tracking": tracking_summary,
    }


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api/issues")

    @r.get("")
    async def list_issues(
        request: Request,
        repo: str | None = None,
        user: User = Depends(current_user),
    ) -> list[dict[str, Any]]:
        """List open issues across visible repositories (or one ``repo``), ranked by
        issue priority (tier first, score second), with category, baseline/AI score,
        verification verdict, pending drafts, and active jobs."""
        service = service_of(request)
        if repo:
            repo = repo_param(repo)
            await require_view(service, user, repo)
            repos = [repo]
        else:
            repos = await visible_repos(service, user)

        out: list[tuple[tuple[int, float], dict[str, Any]]] = []
        jobs = await service.store.list_jobs(ACTIVE_JOBS, limit=1000)
        active_by_issue: dict[tuple[str, int], dict[str, Any]] = {}
        for job in jobs:
            if (
                job.playbook in ("issue_evaluate", "issue_diagnose")
                and job.repo
                and job.number is not None
            ):
                first = job.events[0].get("id") if job.events else None
                active_by_issue[(job.repo, job.number)] = {
                    "id": job.id,
                    "event": first or job.id,
                    "playbook": job.playbook,
                    "status": job.status.value,
                }

        for rname in repos:
            issues = await service.store.list_issue_snapshots(rname, open_only=True)
            if not issues:
                try:
                    await sync_repo_issues(service, rname)
                    issues = await service.store.list_issue_snapshots(
                        rname, open_only=True
                    )
                except Exception as e:
                    log.warning("could not sync issues for %s: %s", rname, e)
            evals = {
                e.number: e for e in await service.store.list_issue_evaluations(rname)
            }
            diags = {
                d.number: d for d in await service.store.list_issue_diagnoses(rname)
            }
            pending_proposals = await service.store.list_proposals(
                ProposalState.PENDING, rname
            )
            draft_counts: dict[int, int] = {}
            for prop in pending_proposals:
                act = await service.store.get_action(prop.action_id)
                if (
                    act is not None
                    and act.action.number is not None
                    and act.action.kind in ISSUE_ACTION_KINDS
                ):
                    draft_counts[act.action.number] = (
                        draft_counts.get(act.action.number, 0) + 1
                    )
            profile = await service.profiles.active(rname)
            goals = (
                await service.knowledge.stage_goals(rname, profile)
                if profile is not None
                else []
            )
            now = service.a.clock.now()
            ev_by_num = {
                issue.number: evals.get(issue.number)
                or heuristic_issue_evaluation(issue, goals, now)
                for issue in issues
            }
            tracking_nums = [
                issue.number
                for issue in issues
                if ev_by_num[issue.number].effective_category == "tracking"
                or is_tracking_issue(issue)
            ]
            state_keys = [
                k
                for num in tracking_nums
                for k in (
                    resolved_comments_key(rname, num),
                    comment_triage_key(rname, num),
                )
            ]
            states = await service.store.get_states(state_keys) if state_keys else {}
            iss_assign_by_num: dict[int, list[dict[str, Any]]] = {}
            for a in await service.store.list_issue_assignees(rname):
                iss_assign_by_num.setdefault(a.number, []).append(
                    a.model_dump(mode="json")
                )
            for issue in issues:
                ev = ev_by_num[issue.number]
                board = await _build_tracking_board(
                    service,
                    issue,
                    ev,
                    include_local_prs=False,
                    resolved=load_resolved_comments(
                        states.get(resolved_comments_key(rname, issue.number))
                    ),
                    triages=load_comment_triages(
                        states.get(comment_triage_key(rname, issue.number))
                    ),
                )
                row = _serialize_row(
                    issue,
                    ev,
                    diags.get(issue.number),
                    draft_counts.get(issue.number, 0),
                    active_by_issue.get((rname, issue.number)),
                    board.summary.model_dump(mode="json")
                    if board is not None
                    else None,
                    iss_assign_by_num.get(issue.number),
                )
                out.append((issue_priority_key(ev), row))

        out.sort(key=lambda pair: (pair[0], -pair[1]["number"]))
        return [row for _, row in out]

    @r.post("/sync")
    async def sync_issues(
        request: Request,
        repo: str | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Refresh open issues from the forge for one repository or all visible ones."""
        service = service_of(request)
        if repo:
            repo = repo_param(repo)
            await require_view(service, user, repo)
            repos = [repo]
        else:
            repos = await visible_repos(service, user)
        counts: dict[str, int] = {}
        for rname in repos:
            synced = await sync_repo_issues(service, rname)
            counts[rname] = len(synced)
        return {"repos": counts, "total": sum(counts.values())}

    @r.post("/evaluate")
    async def evaluate_batch(
        request: Request,
        body: IssueEvaluateBody,
        user: User = Depends(current_user),
    ) -> list[dict[str, Any]]:
        """Queue agent priority evaluation for selected issues or all open issues in ``repo``."""
        service = service_of(request)
        repo = repo_param(body.repo)
        await require_grant(service, user, repo, Grant.SCORE, "evaluate issues")
        if body.agent:
            check_agent(service, body.agent)
        if body.numbers is not None:
            numbers = list(dict.fromkeys(body.numbers))[:MAX_ISSUE_BATCH]
        else:
            issues = await service.store.list_issue_snapshots(repo, open_only=True)
            if not issues:
                issues = await sync_repo_issues(service, repo)
            numbers = [i.number for i in issues][:MAX_ISSUE_BATCH]

        batch = new_id("batch")
        running: dict[int, Any] = {}
        for job in await service.store.list_jobs(ACTIVE_JOBS, limit=2000):
            if (
                job.playbook == "issue_evaluate"
                and job.repo == repo
                and job.number is not None
            ):
                running[job.number] = job

        results: list[dict[str, Any]] = []
        for number in numbers:
            existing = running.get(number)
            if existing is not None:
                first = existing.events[0].get("id") if existing.events else None
                results.append(
                    {
                        "repo": repo,
                        "number": number,
                        "run": "joined",
                        "event": first or existing.id,
                    }
                )
                continue
            event = Event(
                kind=EventKind.DASHBOARD_COMMAND,
                repo=repo,
                number=number,
                payload={
                    "command": "issue_evaluate",
                    "by": user.login,
                    "batch": batch,
                    **({"agent": body.agent} if body.agent else {}),
                },
                source="dashboard",
            )
            await service.bus.publish(event)
            results.append(
                {"repo": repo, "number": number, "run": "queued", "event": event.id}
            )
        return results

    @r.get("/{repo:path}/{number:int}")
    async def issue_detail(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Full view of one issue: body & comments, priority evaluation, verification
        diagnosis, editable reply proposals, actions, and active jobs."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_view(service, user, repo)

        issue = await service.store.get_issue_snapshot(repo, number)
        needs_fetch = (
            issue is None
            or issue.state.upper() == "OPEN"
            or (issue.comments_count > 0 and not issue.comments)
            or (
                is_tracking_issue(issue)
                and not issue.linked_prs
                and bool(issue.comments)
                and any("/pull/" in c.body or "#" in c.body for c in issue.comments)
            )
        )
        prev_issue = issue
        refreshed_fresh = False
        if needs_fetch:
            try:
                fresh = await service.a.forge.get_issue(repo, number)
            except Exception as e:
                log.warning("could not refresh %s#%s from forge: %s", repo, number, e)
                fresh = None
            if fresh is not None:
                # Preserve a comment the actuator just posted if the forge read lags.
                if issue is not None and issue.comments:
                    fresh_ids = {c.id for c in fresh.comments}
                    cutoff = service.a.clock.now() - timedelta(seconds=120)
                    recent_own = [
                        c
                        for c in issue.comments
                        if c.id not in fresh_ids
                        and parse_markers(c.body)
                        and (c.created_at is None or c.created_at >= cutoff)
                    ]
                    if recent_own:
                        merged_comments = [*fresh.comments, *recent_own]
                        fresh = fresh.model_copy(
                            update={
                                "comments": merged_comments,
                                "comments_count": max(
                                    fresh.comments_count, len(merged_comments)
                                ),
                            }
                        )
                await service.store.save_issue_snapshot(fresh)
                issue = fresh
                refreshed_fresh = True
        if issue is None:
            raise HTTPException(404, f"{repo}#{number} not found")

        profile = await service.profiles.active(repo)
        goals = (
            await service.knowledge.stage_goals(repo, profile)
            if profile is not None
            else []
        )
        ev = await service.store.get_issue_evaluation(repo, number)
        if ev is None:
            ev = heuristic_issue_evaluation(issue, goals, service.a.clock.now())
            await service.store.save_issue_evaluation(ev)
        elif (
            ev.evaluated_by == "heuristic"
            and ev.category_override is None
            and ev.category != "tracking"
            and is_tracking_issue(issue)
        ):
            ev = recompute_issue_priority(
                ev.model_copy(update={"category": "tracking"}),
                goals,
                issue_haystack(issue, ev),
                service.a.clock.now(),
            )
            await service.store.save_issue_evaluation(ev)
        diag = await service.store.get_issue_diagnosis(repo, number)
        if refreshed_fresh and (
            ev.effective_category == "tracking" or is_tracking_issue(issue)
        ):
            await service.poller.queue_tracking_comment_triage(prev_issue, issue)
        tracking = await _build_tracking_board(service, issue, ev)

        actions = await service.store.list_actions(
            repo=repo,
            number=number,
            kinds=list(ISSUE_ACTION_KINDS),
            limit=50,
        )
        pending_props = await service.store.list_proposals(ProposalState.PENDING, repo)
        proposals = []
        for prop in pending_props:
            act = await service.store.get_action(prop.action_id)
            if (
                act is not None
                and act.action.number == number
                and act.action.kind in ISSUE_ACTION_KINDS
            ):
                from .translate import normalize_lang_code

                prof = await service.profiles.active(repo)
                pub_lang = normalize_lang_code(prof.languages.public if prof else "en")
                proposals.append(
                    {
                        **prop.model_dump(mode="json"),
                        "action": act.model_dump(mode="json"),
                        "can_decide": True,
                        "public_language": pub_lang,
                        "requester": prop.requested_by
                        or act.action.provenance.requested_by,
                    }
                )

        repo_info = await service.view_repo(repo)
        svc_assignees = [
            a.model_dump(mode="json")
            for a in await service.store.list_issue_assignees(repo, number)
        ]
        return {
            "issue": issue.model_dump(mode="json"),
            "service_assignees": svc_assignees,
            "evaluation": {
                **ev.model_dump(mode="json"),
                "effective_category": ev.effective_category,
            },
            "diagnosis": diag.model_dump(mode="json") if diag is not None else None,
            "tracking": tracking.model_dump(mode="json")
            if tracking is not None
            else None,
            "proposals": proposals,
            "actions": [a.model_dump(mode="json") for a in actions],
            "base_category_scores": BASE_CATEGORY_SCORES,
            "categories": list(ISSUE_CATEGORIES),
            "tiers": list(ISSUE_TIER_ORDER),
            "repo_labels": repo_info.labels,
        }

    @r.post("/{repo:path}/{number:int}/refresh")
    async def refresh_issue(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = repo_param(repo)
        await require_view(service, user, repo)
        prev = await service.store.get_issue_snapshot(repo, number)
        fresh = await service.a.forge.get_issue(repo, number)
        if fresh is None:
            raise HTTPException(404, f"{repo}#{number} not found")
        await service.store.save_issue_snapshot(fresh)
        ev = await service.store.get_issue_evaluation(repo, number)
        if (
            ev is not None and ev.effective_category == "tracking"
        ) or is_tracking_issue(fresh):
            await service.poller.queue_tracking_comment_triage(prev, fresh)
        return {"issue": fresh.model_dump(mode="json")}

    @r.post("/{repo:path}/{number:int}/override")
    async def override_issue(
        request: Request,
        repo: str,
        number: int,
        body: IssueOverrideBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Override an issue's priority tier, category, or manual boost."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_grant(
            service, user, repo, Grant.PRIORITY, "override issue priority"
        )
        issue = await service.store.get_issue_snapshot(
            repo, number
        ) or await service.a.forge.get_issue(repo, number)
        if issue is None:
            raise HTTPException(404, f"{repo}#{number} not found")
        if (
            body.tier is not None
            and body.tier != ""
            and body.tier not in ISSUE_TIER_ORDER
        ):
            raise HTTPException(
                400, f"unknown tier {body.tier!r}; expected one of {ISSUE_TIER_ORDER}"
            )
        profile = await service.profiles.active(repo)
        goals = (
            await service.knowledge.stage_goals(repo, profile)
            if profile is not None
            else []
        )
        now = service.a.clock.now()
        ev = await service.store.get_issue_evaluation(
            repo, number
        ) or heuristic_issue_evaluation(issue, goals, now)
        updates: dict[str, Any] = {
            "override_by": user.login,
            "override_at": now,
            "override_reason": body.reason.strip() or ev.override_reason,
        }
        if body.tier is not None:
            updates["tier_override"] = body.tier or None
        if body.category is not None:
            updates["category_override"] = body.category
        if body.manual_boost is not None:
            updates["manual_boost"] = body.manual_boost
        ev = recompute_issue_priority(
            ev.model_copy(update=updates), goals, issue_haystack(issue, ev), now
        )
        await service.store.save_issue_evaluation(ev)
        await service.store.add_audit(
            AuditEntry(
                kind="issue_override",
                repo=repo,
                number=number,
                actor=user.login,
                summary=(
                    f"issue #{number}: category={ev.effective_category}, "
                    f"tier={ev.tier} ({ev.total})"
                    + (f" — {body.reason.strip()}" if body.reason.strip() else "")
                ),
            )
        )
        return {
            **ev.model_dump(mode="json"),
            "effective_category": ev.effective_category,
        }

    @r.post("/{repo:path}/{number:int}/evaluate")
    async def evaluate_one(
        request: Request,
        repo: str,
        number: int,
        body: IssueDiagnoseBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Run AI priority evaluation for a single issue."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_grant(service, user, repo, Grant.SCORE, "evaluate issues")
        agent = body.agent if body else None
        if agent:
            check_agent(service, agent)
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={
                "command": "issue_evaluate",
                "by": user.login,
                **({"agent": agent} if agent else {}),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"repo": repo, "number": number, "run": "queued", "event": event.id}

    @r.post("/{repo:path}/{number:int}/diagnose")
    async def diagnose_issue(
        request: Request,
        repo: str,
        number: int,
        body: IssueDiagnoseBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """One-click issue verification against the codebase + editable reply draft."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_grant(
            service, user, repo, Grant.REVIEW_ANY, "verify and diagnose issues"
        )
        agent = body.agent if body else None
        instructions = body.instructions.strip() if body else ""
        if agent:
            check_agent(service, agent)
        for job in await service.store.list_jobs(ACTIVE_JOBS, limit=1000):
            if (
                job.playbook == "issue_diagnose"
                and job.repo == repo
                and job.number == number
            ):
                first = job.events[0].get("id") if job.events else None
                return {
                    "repo": repo,
                    "number": number,
                    "run": "joined",
                    "event": first or job.id,
                }
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={
                "command": "issue_diagnose",
                "by": user.login,
                **({"agent": agent} if agent else {}),
                **({"instructions": instructions} if instructions else {}),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"repo": repo, "number": number, "run": "queued", "event": event.id}

    @r.post("/{repo:path}/{number:int}/draft")
    async def create_reply_draft(
        request: Request,
        repo: str,
        number: int,
        body: IssueDraftBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Create a manual editable reply draft (``issue.comment`` proposal) for an issue."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_view(service, user, repo)
        action = make_action(
            ActionKind.ISSUE_COMMENT,
            repo,
            IssueCommentPayload(body=body.body.strip()),
            number=number,
            discriminator=f"manual:{new_id('reply')}",
            rationale=f"reply drafted by {user.login} for issue #{number}",
            draft_for=user.login,
        )
        action.provenance.requested_by = user.login
        record = await service.pipeline.submit(action, force_propose=True)
        proposal = await service.store.proposal_for_action(record.action.id)
        return {
            "action_id": record.action.id,
            "proposal_id": proposal.id if proposal else None,
            "status": record.status.value,
        }

    @r.post("/{repo:path}/{number:int}/tasks/preview")
    async def preview_task_updates(
        request: Request,
        repo: str,
        number: int,
        body: TaskPreviewBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Preview exact Markdown diff of staged task board edits without mutating anything."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_view(service, user, repo)
        issue = await service.store.get_issue_snapshot(
            repo, number
        ) or await service.a.forge.get_issue(repo, number)
        if issue is None:
            raise HTTPException(404, f"{repo}#{number} not found")
        preview = apply_task_updates(issue.title, issue.body, body.operations)
        return preview.model_dump(mode="json")

    @r.post("/{repo:path}/{number:int}/tasks/apply")
    async def apply_task_board_updates(
        request: Request,
        repo: str,
        number: int,
        body: TaskApplyBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Create an editable ``issue.edit`` proposal (always run as the approving
        maintainer) for staged task-board changes, plus an optional paired
        ``issue.comment`` proposal."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_view(service, user, repo)
        issue = await service.a.forge.get_issue(
            repo, number
        ) or await service.store.get_issue_snapshot(repo, number)
        if issue is None:
            raise HTTPException(404, f"{repo}#{number} not found")
        await service.store.save_issue_snapshot(issue)

        if body.custom_body is not None:
            new_body = body.custom_body
        else:
            preview = apply_task_updates(issue.title, issue.body, body.operations)
            new_body = preview.new_body

        if new_body == issue.body and not body.reply_body.strip():
            raise HTTPException(400, "no changes to apply")

        edit_proposal_id: str | None = None
        edit_action_id: str | None = None
        if new_body != issue.body:
            edit_action = make_action(
                ActionKind.ISSUE_EDIT,
                repo,
                IssueEditPayload(
                    title=issue.title,
                    body=new_body,
                    base_body=issue.body,
                ),
                number=number,
                discriminator=f"tasks:{new_id('edit')}",
                rationale=(
                    f"sync {len(body.operations) or 1} task tracker update(s) on "
                    f"issue #{number} by {user.login}"
                ),
                draft_for=user.login,
            )
            edit_action.provenance.requested_by = user.login
            rec = await service.pipeline.submit(edit_action, force_propose=True)
            prop = await service.store.proposal_for_action(rec.action.id)
            edit_action_id = rec.action.id
            edit_proposal_id = prop.id if prop else None

        reply_proposal_id: str | None = None
        reply_action_id: str | None = None
        if body.reply_body.strip():
            reply_action = make_action(
                ActionKind.ISSUE_COMMENT,
                repo,
                IssueCommentPayload(body=body.reply_body.strip()),
                number=number,
                discriminator=f"tasks-reply:{new_id('reply')}",
                rationale=f"paired reply drafted by {user.login} for issue #{number}",
                draft_for=user.login,
            )
            reply_action.provenance.requested_by = user.login
            rec_r = await service.pipeline.submit(reply_action, force_propose=True)
            prop_r = await service.store.proposal_for_action(rec_r.action.id)
            reply_action_id = rec_r.action.id
            reply_proposal_id = prop_r.id if prop_r else None

        return {
            "edit_action_id": edit_action_id,
            "edit_proposal_id": edit_proposal_id,
            "reply_action_id": reply_action_id,
            "reply_proposal_id": reply_proposal_id,
        }

    @r.post("/{repo:path}/{number:int}/comments/{comment_id:int}/draft-reply")
    async def draft_comment_reply(
        request: Request,
        repo: str,
        number: int,
        comment_id: int,
        body: CommentReplyBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Run a codebase-aware agent to draft a reply to one specific comment on an issue."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_grant(
            service, user, repo, Grant.REVIEW_ANY, "draft codebase-aware issue replies"
        )
        agent = body.agent if body else None
        instructions = body.instructions.strip() if body else ""
        task_id = body.task_id.strip() if (body and body.task_id) else None
        if agent:
            check_agent(service, agent)
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={
                "command": "issue_diagnose",
                "by": user.login,
                "comment_id": comment_id,
                **({"task_id": task_id} if task_id else {}),
                **({"agent": agent} if agent else {}),
                **({"instructions": instructions} if instructions else {}),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {
            "repo": repo,
            "number": number,
            "comment_id": comment_id,
            "run": "queued",
            "event": event.id,
        }

    @r.post("/{repo:path}/{number:int}/comments/resolve")
    async def resolve_comments(
        request: Request,
        repo: str,
        number: int,
        body: CommentResolveBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Mark one or more tracking-issue comments resolved or reopened in the
        service store without posting anything to the forge."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_grant(
            service, user, repo, Grant.REVIEW_ANY, "resolve tracking issue comments"
        )
        issue = await service.store.get_issue_snapshot(
            repo, number
        ) or await service.a.forge.get_issue(repo, number)
        if issue is None:
            raise HTTPException(404, f"{repo}#{number} not found")

        known_ids = {c.id for c in issue.comments}
        unique_ids = list(dict.fromkeys(body.comment_ids))
        target_ids = (
            [cid for cid in unique_ids if cid in known_ids] if known_ids else unique_ids
        )

        key = resolved_comments_key(repo, number)
        current = load_resolved_comments(await service.store.get_state(key))
        now = service.a.clock.now()
        if body.resolved:
            for cid in target_ids:
                current[cid] = ResolvedComment(comment_id=cid, by=user.login, at=now)
        else:
            for cid in target_ids:
                current.pop(cid, None)

        await service.store.set_state(
            key,
            {str(k): v.model_dump(mode="json") for k, v in current.items()},
        )
        if target_ids:
            verb = "resolved" if body.resolved else "reopened"
            await service.store.add_audit(
                AuditEntry(
                    kind="issue_comment_resolve",
                    repo=repo,
                    number=number,
                    actor=user.login,
                    summary=f"issue #{number}: {verb} {len(target_ids)} comment(s)",
                )
            )
        return {
            "repo": repo,
            "number": number,
            "resolved": body.resolved,
            "comment_ids": target_ids,
            "count": len(target_ids),
        }

    @r.post("/{repo:path}/{number:int}/comments/triage")
    async def triage_comments(
        request: Request,
        repo: str,
        number: int,
        body: CommentTriageBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Queue quick-model reply-necessity triage for unhandled tracking-issue comments."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_grant(
            service, user, repo, Grant.REVIEW_ANY, "triage tracking issue comments"
        )
        agent = body.agent if body else None
        if agent:
            check_agent(service, agent)
        for job in await service.store.list_jobs(ACTIVE_JOBS, limit=1000):
            if (
                job.playbook == "issue_comment_triage"
                and job.repo == repo
                and job.number == number
            ):
                first = job.events[0].get("id") if job.events else None
                return {
                    "repo": repo,
                    "number": number,
                    "run": "joined",
                    "event": first or job.id,
                }
        event = Event(
            kind=EventKind.ISSUE_COMMENT_TRIAGE,
            repo=repo,
            number=number,
            payload={
                "by": user.login,
                **(
                    {"comment_ids": body.comment_ids}
                    if body and body.comment_ids
                    else {}
                ),
                **({"agent": agent} if agent else {}),
                **({"force": True} if body and body.force else {}),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {
            "repo": repo,
            "number": number,
            "run": "queued",
            "event": event.id,
        }

    @r.post("/{repo:path}/{number:int}/tasks/nudge-draft")
    async def create_task_nudge_draft(
        request: Request,
        repo: str,
        number: int,
        body: TaskNudgeDraftBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Instant zero-cost editable reply draft for common tracker workflows
        (congrats on merged PR, stale-claim check-in, or quick claim welcome)."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_view(service, user, repo)
        assignee = body.assignee.lstrip("@").strip()
        label = (
            f"**{body.scope.strip()}** ({body.task_title})"
            if body.scope.strip()
            else f"**{body.task_title}**"
        )
        pr_str = ", ".join(p.strip() for p in body.prs if p.strip())

        if body.kind == "congrats":
            pr_note = f"{pr_str} is now merged, and " if pr_str else ""
            text = (
                f"Congratulations @{assignee}, and thank you for the {label} integration! "
                f"{pr_note}I've marked the task as done in the tracker.\n\n"
                "Really appreciate the contribution — looking forward to seeing more from you!"
            )
        elif body.kind == "stale":
            days_note = (
                f" (~{body.days_inactive} days since the last update)"
                if body.days_inactive
                else ""
            )
            text = (
                f"Hi @{assignee}, just checking in on {label}{days_note} — "
                "are you still actively working on this, or have you run into any blockers we can help with?\n\n"
                "No rush at all; just let us know if you'd like to keep it reserved or open it up for other contributors."
            )
        else:
            pr_note = f" and linked {pr_str}" if pr_str else ""
            text = (
                f"Welcome @{assignee}, and thanks for claiming {label}! "
                f"I've marked it as in progress in the tracker{pr_note}.\n\n"
                "Feel free to drop any questions here if you hit blockers. Looking forward to your PR!"
            )

        action = make_action(
            ActionKind.ISSUE_COMMENT,
            repo,
            IssueCommentPayload(body=text),
            number=number,
            discriminator=f"nudge:{body.kind}:{new_id('reply')}",
            rationale=f"{body.kind} reply drafted by {user.login} for @{assignee} on #{number}",
            draft_for=user.login,
        )
        action.provenance.requested_by = user.login
        record = await service.pipeline.submit(action, force_propose=True)
        proposal = await service.store.proposal_for_action(record.action.id)
        return {
            "action_id": record.action.id,
            "proposal_id": proposal.id if proposal else None,
            "status": record.status.value,
        }

    return r
