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

"""Task mainlines (roadmap), Feishu document sources & sync, and service-level
Feishu credential status/testing endpoints."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..domain.access import Grant
from ..domain.actions import (
    ActionKind,
    IssueEditPayload,
    MemoryChangePayload,
    make_action,
)
from ..domain.events import Event, EventKind
from ..domain.ids import new_id
from ..domain.issue_tasks import TaskUpdateOp, apply_task_updates
from ..domain.issues import is_tracking_issue
from ..domain.mainlines import (
    FEISHU_SECRETS,
    AlignmentKind,
    FeishuSourceConfig,
    FeishuSourceRole,
    Mainline,
    MainlineRoadmap,
    PrMainlineMatch,
    parse_feishu_url,
    reconcile_roadmap,
)
from ..domain.memory import MemoryChange, MemoryChangeState, Tier
from ..domain.pr_taxonomy import slugify
from ..domain.records import AuditEntry, JobStatus
from ..domain.review import ReviewState, classify_review_state
from ..playbooks.mainline_sync import (
    MAINLINE_DRAFT_STATE,
    load_alignments,
    load_cached_doc,
    load_mainline_draft,
    save_alignments,
)
from ..profiles.knowledge import dump_mainlines, mainlines_path
from ..service import Service
from .api import (
    _repo,
    require_grant,
    require_propose,
    require_view,
    service_of,
    shows_gate,
    shows_owner,
)
from .auth import User, current_user
from .chat import check_agent

ACTIVE_JOBS = (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING)
NEEDS_REVIEW_STATES = {
    ReviewState.NEW_REVIEW,
    ReviewState.FOLLOWUP_REVIEW,
    ReviewState.APPROVED_NEW_COMMITS,
}


class FeishuTestBody(BaseModel):
    send_test_card: bool = False
    chat_id: str | None = None


class MainlinesSaveBody(BaseModel):
    sources: list[FeishuSourceConfig] = Field(default_factory=list, max_length=20)
    mainlines: list[Mainline] = Field(default_factory=list, max_length=20)
    notes: str = Field(default="", max_length=2000)


class SourceAddBody(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=1, max_length=500)
    role: FeishuSourceRole = "roadmap"
    sync_now: bool = False


class MainlineSyncBody(BaseModel):
    agent: str | None = None
    mode: Literal["sync", "align"] = "sync"


class MainlineParseBody(BaseModel):
    markdown: str = Field(min_length=10, max_length=60_000)
    title: str = Field(default="Planning notes", max_length=120)
    agent: str | None = None


class PrMainlineOverrideBody(BaseModel):
    mainline_id: str | None = None
    deliverable_id: str | None = None
    alignment: AlignmentKind | None = None
    reset: bool = False


class GapToTrackingBody(BaseModel):
    issue_number: int
    section: str = Field(default="", max_length=120)


def pr_mainline_row(
    number: int,
    roadmap: MainlineRoadmap | None,
    alignments: dict[int, PrMainlineMatch],
    *,
    category_id: str | None = None,
    topic_id: str | None = None,
) -> dict[str, Any] | None:
    """Serialize one PR's mainline alignment for PR list and PR detail responses."""
    if roadmap is None or not roadmap.mainlines:
        return None
    match = alignments.get(number)
    ml = roadmap.mainline(match.mainline_id) if match else None
    deliv = None
    alignment: AlignmentKind = match.alignment if match else "off_track"
    overridden = bool(match and match.overridden)

    if ml is not None and match and match.deliverable_id:
        deliv = next((d for d in ml.deliverables if d.id == match.deliverable_id), None)

    # Fallback to explicit links in roadmap if alignment cache has not run yet
    if ml is None:
        for cand in roadmap.mainlines:
            if cand.status != "active":
                continue
            for d in cand.deliverables:
                if number in d.linked_prs or (topic_id and topic_id in d.linked_topics):
                    ml = cand
                    deliv = d
                    alignment = (
                        "critical_path"
                        if (d.critical_path or cand.priority == "P0")
                        else "on_track"
                    )
                    break
            if ml is not None:
                break
    if ml is None and category_id:
        for cand in roadmap.mainlines:
            if cand.status == "active" and category_id in cand.linked_categories:
                ml = cand
                alignment = "on_track"
                break

    if ml is None:
        return None
    return {
        "mainline_id": ml.id,
        "mainline_title": ml.title,
        "mainline_priority": ml.priority,
        "mainline_color": ml.color,
        "deliverable_id": deliv.id if deliv else None,
        "deliverable_title": deliv.title if deliv else None,
        "alignment": alignment,
        "rationale": match.rationale if match else "",
        "overridden": overridden,
    }


async def _commit_roadmap(
    service: Service,
    repo: str,
    profile: Any,
    user: User,
    roadmap: MainlineRoadmap,
    title: str,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Save ``roadmap`` to ``roadmap/mainlines.yaml`` via MemoryChange & ConfigGate."""
    decision = await service.gate.check(repo, user.login, profile, person=True)
    path = mainlines_path(repo)
    change = MemoryChange(
        tier=Tier.T2,
        title=title,
        description=f"{len(roadmap.mainlines)} mainlines, {len(roadmap.sources)} sources by @{user.login}.",
        files={path: dump_mainlines(roadmap)},
        repos=[repo],
        author=user.login,
        requested_by=user.login,
        from_own_signals=False,
        created_at=service.a.clock.now(),
    )
    await service.store.save_memory_change(change)
    await service.pipeline.submit(
        make_action(
            ActionKind.MEMORY_CHANGE,
            repo,
            MemoryChangePayload(change_id=change.id),
            discriminator=change.id,
        )
    )
    await service.actuator.drain()
    if decision.allowed:
        await service.approve_memory_change(change.id, user.login)
    fresh = await service.store.get_memory_change(change.id)
    applied = bool(fresh and fresh.state == MemoryChangeState.MERGED)
    await service.store.add_audit(
        AuditEntry(
            kind="mainlines",
            repo=repo,
            actor=user.login,
            summary=f"{'saved' if applied else 'proposed'} {title}",
            data={"change": change.id, "applied": applied},
        )
    )
    return (
        applied,
        "" if applied else decision.reason,
        fresh.model_dump(mode="json") if fresh else None,
    )


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    # -- Service-level Feishu settings & connection check ------------------------

    @r.get("/settings/feishu")
    async def feishu_settings(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        gate = await shows_owner(service, user.login)
        secrets = (
            [
                s.model_dump(mode="json")
                for s in await service.a.secrets.describe(list(FEISHU_SECRETS))
            ]
            if service.a.secrets is not None
            else [
                {"name": name, "configured": False, "source": "missing"}
                for name in FEISHU_SECRETS
            ]
        )
        st = (
            await service.a.feishu.status()
            if service.a.feishu is not None
            else {"app_configured": False, "webhook_configured": False}
        )
        return {
            "secrets": secrets,
            "app_configured": bool(st.get("app_configured")),
            "webhook_configured": bool(st.get("webhook_configured")),
            "can_configure": gate.allowed,
            "reason": gate.reason,
        }

    @r.post("/settings/feishu/test")
    async def feishu_test(
        request: Request,
        body: FeishuTestBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        decision = await service.service_gate(user.login)
        if not decision.allowed:
            raise HTTPException(403, decision.reason)
        if service.a.feishu is None:
            raise HTTPException(409, "Feishu adapter is not enabled on this host")
        result = await service.a.feishu.check_connection()
        if body.send_test_card and result.get("ok"):
            card = {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {
                        "tag": "plain_text",
                        "content": "auto-maintainer Feishu check",
                    },
                    "template": "blue",
                },
                "elements": [
                    {
                        "tag": "markdown",
                        "content": f"Connection test triggered by **@{user.login}** succeeded.",
                    }
                ],
            }
            try:
                sent = await service.a.feishu.send_card(card, chat_id=body.chat_id)
                result["card_sent"] = sent
            except Exception as exc:
                result["card_sent"] = False
                result["card_error"] = str(exc)
        return result

    # -- Repository mainlines, Feishu sources, draft, reconciliation -------------

    @r.get("/repos/{repo:path}/mainlines")
    async def get_mainlines(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        profile = await service.profiles.active(repo)
        gate = await shows_gate(service, user, repo, profile) if profile else None
        roadmap = await service.knowledge.mainlines(repo)
        draft = await load_mainline_draft(service.store, repo)
        open_prs = await service.store.list_snapshots(repo, open_only=True)
        all_prs = await service.store.list_snapshots(repo, open_only=False)
        open_issues = await service.store.list_issue_snapshots(repo, open_only=True)
        cls_map = {
            c.number: c for c in await service.store.list_pr_classifications(repo)
        }
        alignments = await load_alignments(service.store, repo)

        ids = service.info.identities | (
            set(profile.people.review_identities) if profile else set()
        )
        own = await service.posted_as_people(repo)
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
            if any(c.failed for c in pr.checks):
                failing_ci_nums.add(pr.number)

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

        gaps: list[dict[str, Any]] = []
        drifts: list[dict[str, Any]] = []
        blockers: list[dict[str, Any]] = []
        if roadmap is not None and reconciled is not None:
            for ml in roadmap.mainlines:
                for d in ml.deliverables:
                    prog = reconciled.deliverable_progress.get(d.id)
                    if prog is None:
                        continue
                    base_item = {
                        "mainline_id": ml.id,
                        "mainline_title": ml.title,
                        "mainline_priority": ml.priority,
                        "mainline_color": ml.color,
                        "deliverable_id": d.id,
                        "deliverable_title": d.title,
                        "description": d.description,
                        "owner": d.owner,
                        "owner_raw": d.owner_raw,
                        "critical_path": d.critical_path,
                        "due_date": d.due_date,
                        "stage": prog.stage,
                        "open_prs": prog.open_prs,
                        "failing_prs": prog.failing_prs,
                        "merged_prs": prog.merged_prs,
                        "open_issues": prog.open_issues,
                        "drift": prog.drift,
                    }
                    if prog.stage == "gap":
                        gaps.append(base_item)
                    if prog.drift:
                        drifts.append(base_item)
                    if prog.stage == "blocked" or (
                        d.critical_path and prog.stage in ("gap", "blocked")
                    ):
                        blockers.append(base_item)

        # Cached doc info per Feishu source
        cached_docs: dict[str, dict[str, Any]] = {}
        if roadmap is not None:
            for src in roadmap.sources:
                cached = await load_cached_doc(service.store, repo, src.id)
                if cached is not None:
                    cached_docs[src.id] = {
                        "title": cached.title,
                        "revision": cached.revision,
                        "fetched_at": cached.fetched_at.isoformat(),
                        "records_count": len(cached.records),
                    }

        feishu_st = (
            await service.a.feishu.status()
            if service.a.feishu is not None
            else {"app_configured": False, "webhook_configured": False}
        )
        active_jobs = await service.store.list_jobs(
            list(ACTIVE_JOBS), repo=repo, playbooks=["mainline_sync"], limit=5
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
        tracking_issues = [
            {"number": i.number, "title": i.title}
            for i in open_issues
            if is_tracking_issue(i)
        ]

        return {
            "repo": repo,
            "roadmap": roadmap.model_dump(mode="json") if roadmap else None,
            "draft": draft,
            "summaries": [s.model_dump(mode="json") for s in reconciled.summaries]
            if reconciled
            else [],
            "deliverable_progress": {
                k: v.model_dump(mode="json")
                for k, v in reconciled.deliverable_progress.items()
            }
            if reconciled
            else {},
            "gaps": gaps,
            "drifts": drifts,
            "blockers": blockers,
            "focus_ratio": reconciled.focus_ratio.model_dump(mode="json")
            if reconciled
            else {
                "critical_path": 0,
                "critical_path_needs_review": 0,
                "on_track": 0,
                "on_track_needs_review": 0,
                "off_track": len(open_prs),
                "off_track_needs_review": len(needs_review_nums),
                "total_open": len(open_prs),
            },
            "feishu_status": {**feishu_st, "cached_docs": cached_docs},
            "tracking_issues": tracking_issues,
            "can_configure": bool(gate and gate.allowed),
            "gate": {
                "allowed": gate.allowed,
                "reason": gate.reason,
                "required": gate.required,
            }
            if gate
            else None,
            "active_job": active_job,
        }

    @r.put("/repos/{repo:path}/mainlines")
    async def save_mainlines(
        request: Request,
        repo: str,
        body: MainlinesSaveBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        roadmap = MainlineRoadmap(
            sources=body.sources,
            mainlines=body.mainlines,
            notes=body.notes.strip(),
            updated_at=service.a.clock.now(),
            updated_by=user.login,
        )
        applied, reason, change = await _commit_roadmap(
            service, repo, profile, user, roadmap, f"Update task mainlines for {repo}"
        )
        if applied:
            await service.store.set_state(MAINLINE_DRAFT_STATE.format(repo=repo), None)
        return {
            "applied": applied,
            "reason": reason,
            "change": change,
            "roadmap": roadmap.model_dump(mode="json"),
        }

    @r.post("/repos/{repo:path}/mainlines/sources")
    async def add_feishu_source(
        request: Request,
        repo: str,
        body: SourceAddBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        ref = parse_feishu_url(body.url)
        if ref is None:
            raise HTTPException(
                422,
                "URL must be a Feishu/Lark Docx (/docx/...), Wiki (/wiki/...), or Bitable (/base/...) link",
            )
        current = await service.knowledge.mainlines(repo) or MainlineRoadmap()
        sid = slugify(body.title, fallback=f"feishu_{ref.token[:8]}")
        new_src = FeishuSourceConfig(
            id=sid,
            title=body.title.strip(),
            url=ref.url,
            kind=ref.kind,
            role=body.role,
            enabled=True,
        )
        sources = [s for s in current.sources if s.id != sid and s.url != ref.url]
        sources.append(new_src)
        updated = current.model_copy(
            update={
                "sources": sources,
                "updated_at": service.a.clock.now(),
                "updated_by": user.login,
            }
        )
        applied, reason, change = await _commit_roadmap(
            service,
            repo,
            profile,
            user,
            updated,
            f"Add Feishu source '{new_src.title}' for {repo}",
        )
        sync_event_id: str | None = None
        if applied and body.sync_now:
            ev = Event(
                kind=EventKind.DASHBOARD_COMMAND,
                repo=repo,
                source=f"dashboard:{user.login}",
                payload={"command": "mainline_sync", "by": user.login},
            )
            await service.bus.publish(ev)
            sync_event_id = ev.id
        return {
            "applied": applied,
            "reason": reason,
            "change": change,
            "source": new_src.model_dump(mode="json"),
            "sync_event": sync_event_id,
        }

    @r.delete("/repos/{repo:path}/mainlines/sources/{source_id}")
    async def delete_feishu_source(
        request: Request,
        repo: str,
        source_id: str,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        current = await service.knowledge.mainlines(repo)
        if current is None:
            raise HTTPException(404, "no roadmap configured")
        sources = [s for s in current.sources if s.id != source_id]
        if len(sources) == len(current.sources):
            raise HTTPException(404, f"source {source_id!r} not found")
        updated = current.model_copy(
            update={
                "sources": sources,
                "updated_at": service.a.clock.now(),
                "updated_by": user.login,
            }
        )
        applied, reason, change = await _commit_roadmap(
            service,
            repo,
            profile,
            user,
            updated,
            f"Remove Feishu source {source_id} for {repo}",
        )
        return {"applied": applied, "reason": reason, "change": change}

    @r.post("/repos/{repo:path}/mainlines/sync")
    async def trigger_mainline_sync(
        request: Request,
        repo: str,
        body: MainlineSyncBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_grant(
            service, user, repo, Grant.SCORE, "sync mainlines and align PRs"
        )
        chosen = body.agent.strip() if body.agent and body.agent.strip() else None
        if chosen:
            check_agent(service, chosen)
        cmd = "mainline_align" if body.mode == "align" else "mainline_sync"
        ev = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            source=f"dashboard:{user.login}",
            payload={
                "command": cmd,
                "mode": body.mode,
                "by": user.login,
                "agent": chosen,
            },
        )
        await service.bus.publish(ev)
        return {"run": body.mode, "event": ev.id, "agent": chosen}

    @r.post("/repos/{repo:path}/mainlines/parse")
    async def parse_planning_notes(
        request: Request,
        repo: str,
        body: MainlineParseBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        chosen = body.agent.strip() if body.agent and body.agent.strip() else None
        if chosen:
            check_agent(service, chosen)
        ev = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            source=f"dashboard:{user.login}",
            payload={
                "command": "mainline_parse",
                "mode": "parse",
                "markdown": body.markdown,
                "title": body.title.strip() or "Planning notes",
                "by": user.login,
                "agent": chosen,
            },
        )
        await service.bus.publish(ev)
        return {"run": "parse", "event": ev.id, "agent": chosen}

    @r.post("/repos/{repo:path}/mainlines/draft/apply")
    async def apply_mainline_draft(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        draft = await load_mainline_draft(service.store, repo)
        if draft is None:
            raise HTTPException(404, "no pending mainline draft to apply")
        roadmap = MainlineRoadmap.model_validate(draft["roadmap"]).model_copy(
            update={"updated_at": service.a.clock.now(), "updated_by": user.login}
        )
        applied, reason, change = await _commit_roadmap(
            service,
            repo,
            profile,
            user,
            roadmap,
            f"Apply synced task mainlines for {repo}",
        )
        if applied:
            await service.store.set_state(MAINLINE_DRAFT_STATE.format(repo=repo), None)
        return {
            "applied": applied,
            "reason": reason,
            "change": change,
            "roadmap": roadmap.model_dump(mode="json"),
        }

    @r.delete("/repos/{repo:path}/mainlines/draft")
    async def discard_mainline_draft(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await service.store.set_state(MAINLINE_DRAFT_STATE.format(repo=repo), None)
        return {"discarded": True}

    @r.put("/prs/{repo:path}/{number:int}/mainline")
    async def override_pr_mainline(
        request: Request,
        repo: str,
        number: int,
        body: PrMainlineOverrideBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        roadmap = await service.knowledge.mainlines(repo)
        alignments = await load_alignments(service.store, repo)
        now = service.a.clock.now()

        if body.reset:
            alignments.pop(number, None)
            await save_alignments(service.store, repo, alignments)
            await service.bus.publish(
                Event(kind=EventKind.PR_REFRESHED, repo=repo, number=number)
            )
            return {"mainline": pr_mainline_row(number, roadmap, alignments)}

        ml = (
            roadmap.mainline(body.mainline_id) if roadmap and body.mainline_id else None
        )
        if body.mainline_id and ml is None:
            raise HTTPException(422, f"unknown mainline {body.mainline_id!r}")
        d_id = body.deliverable_id
        if d_id and (ml is None or not any(d.id == d_id for d in ml.deliverables)):
            raise HTTPException(422, f"unknown deliverable {d_id!r}")
        align: AlignmentKind = (
            body.alignment
            if body.alignment
            else ("on_track" if ml is not None else "off_track")
        )
        if ml is None:
            align = "off_track"
        alignments[number] = PrMainlineMatch(
            repo=repo,
            number=number,
            mainline_id=ml.id if ml else None,
            deliverable_id=d_id,
            alignment=align,
            rationale=f"Set by @{user.login}",
            overridden=True,
            override_by=user.login,
            updated_at=now,
        )
        await save_alignments(service.store, repo, alignments)
        await service.bus.publish(
            Event(kind=EventKind.PR_REFRESHED, repo=repo, number=number)
        )
        return {"mainline": pr_mainline_row(number, roadmap, alignments)}

    @r.post("/repos/{repo:path}/mainlines/gaps/{deliverable_id}/to-tracking")
    async def gap_to_tracking_issue(
        request: Request,
        repo: str,
        deliverable_id: str,
        body: GapToTrackingBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Stage an ``issue.edit`` proposal adding a roadmap gap deliverable to a Tracking Issue."""
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        roadmap = await service.knowledge.mainlines(repo)
        if roadmap is None:
            raise HTTPException(404, "no roadmap configured")
        found = roadmap.find_deliverable(deliverable_id)
        if found is None:
            raise HTTPException(404, f"deliverable {deliverable_id!r} not found")
        ml, deliv = found
        issue = await service.store.get_issue_snapshot(repo, body.issue_number)
        if issue is None:
            raise HTTPException(404, f"issue #{body.issue_number} not found")
        op = TaskUpdateOp(
            op="add_task",
            section=body.section.strip() or ml.title,
            title=deliv.title,
            description=deliv.description,
        )
        preview = apply_task_updates(issue.title, issue.body or "", [op])
        if preview.new_body == (issue.body or ""):
            raise HTTPException(400, "task already present in tracking issue")
        action = make_action(
            ActionKind.ISSUE_EDIT,
            repo,
            IssueEditPayload(
                title=issue.title,
                body=preview.new_body,
                base_body=issue.body or "",
            ),
            number=issue.number,
            discriminator=f"gap:{deliverable_id}:{new_id('edit')}",
            rationale=f"Add roadmap gap '{deliv.title}' ({ml.title}) to tracking issue #{issue.number} by @{user.login}",
            draft_for=user.login,
        )
        rec = await service.pipeline.submit(action)
        await service.actuator.drain()
        proposal = await service.store.proposal_for_action(rec.action.id)
        return {
            "status": rec.status,
            "action_id": rec.action.id,
            "proposal_id": proposal.id if proposal else None,
            "issue_number": issue.number,
        }

    return r
