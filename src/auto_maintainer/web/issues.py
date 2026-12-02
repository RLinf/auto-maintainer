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
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..domain.access import Grant
from ..domain.actions import (
    ActionKind,
    IssueCommentPayload,
    ProposalState,
    make_action,
)
from ..domain.events import Event, EventKind
from ..domain.ids import new_id
from ..domain.issues import (
    BASE_CATEGORY_SCORES,
    ISSUE_CATEGORIES,
    ISSUE_TIER_ORDER,
    IssueCategory,
    IssueDiagnosis,
    IssueEvaluation,
    heuristic_issue_evaluation,
    issue_priority_key,
    recompute_issue_priority,
)
from ..domain.records import AuditEntry, JobStatus
from ..domain.snapshot import IssueSnapshot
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


async def sync_repo_issues(service: Service, repo: str) -> list[IssueSnapshot]:
    """Fetch open issues from the forge, save snapshots, mark vanished issues closed,
    and ensure each open issue has at least a baseline heuristic evaluation."""
    fresh = await service.a.forge.list_open_issues(repo)
    open_numbers: set[int] = set()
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
        open_numbers.add(issue.number)
        stored = await service.store.get_issue_snapshot(repo, issue.number)
        # Preserve already-fetched comments when list_open_issues omits them.
        if (
            stored is not None
            and stored.comments
            and not issue.comments
            and stored.comments_count == issue.comments_count
        ):
            issue = issue.model_copy(update={"comments": stored.comments})
        await service.store.save_issue_snapshot(issue)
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
    await service.store.mark_issues_closed(repo, open_numbers)
    return fresh


def _serialize_row(
    issue: IssueSnapshot,
    ev: IssueEvaluation,
    diag: IssueDiagnosis | None,
    pending_drafts: int,
    active_job: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "repo": issue.repo,
        "number": issue.number,
        "title": issue.title,
        "author": issue.author,
        "state": issue.state,
        "labels": issue.labels,
        "assignees": issue.assignees,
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
                    and act.action.kind
                    in (ActionKind.ISSUE_COMMENT, ActionKind.ISSUE_LABEL)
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
            for issue in issues:
                ev = evals.get(issue.number) or heuristic_issue_evaluation(
                    issue, goals, now
                )
                row = _serialize_row(
                    issue,
                    ev,
                    diags.get(issue.number),
                    draft_counts.get(issue.number, 0),
                    active_by_issue.get((rname, issue.number)),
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
        if issue is None or (issue.comments_count > 0 and not issue.comments):
            fresh = await service.a.forge.get_issue(repo, number)
            if fresh is not None:
                await service.store.save_issue_snapshot(fresh)
                issue = fresh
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
        diag = await service.store.get_issue_diagnosis(repo, number)

        actions = await service.store.list_actions(
            repo=repo,
            number=number,
            kinds=[ActionKind.ISSUE_COMMENT, ActionKind.ISSUE_LABEL],
            limit=50,
        )
        pending_props = await service.store.list_proposals(ProposalState.PENDING, repo)
        proposals = []
        for prop in pending_props:
            act = await service.store.get_action(prop.action_id)
            if (
                act is not None
                and act.action.number == number
                and act.action.kind
                in (ActionKind.ISSUE_COMMENT, ActionKind.ISSUE_LABEL)
            ):
                proposals.append(
                    {
                        **prop.model_dump(mode="json"),
                        "action": act.model_dump(mode="json"),
                        "can_decide": True,
                        "requester": prop.requested_by
                        or act.action.provenance.requested_by,
                    }
                )

        repo_info = await service.view_repo(repo)
        return {
            "issue": issue.model_dump(mode="json"),
            "evaluation": {
                **ev.model_dump(mode="json"),
                "effective_category": ev.effective_category,
            },
            "diagnosis": diag.model_dump(mode="json") if diag is not None else None,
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
        fresh = await service.a.forge.get_issue(repo, number)
        if fresh is None:
            raise HTTPException(404, f"{repo}#{number} not found")
        await service.store.save_issue_snapshot(fresh)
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

    return r
