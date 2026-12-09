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

"""PR classification, task-topic clustering, and repository taxonomy API."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..domain.access import Grant
from ..domain.actions import (
    ActionKind,
    LabelPayload,
    MemoryChangePayload,
    make_action,
)
from ..domain.events import Event, EventKind
from ..domain.memory import MemoryChange, MemoryChangeState, Tier
from ..domain.permissions import Permission
from ..domain.pr_taxonomy import (
    DETACHED_TOPIC,
    ClassificationCorrection,
    PrCategoryDef,
    PrClassification,
    PrTaxonomy,
    PrTopic,
    detect_path_overlap,
    slugify,
    top_directories,
)
from ..domain.records import AuditEntry, JobStatus, PrAssignee
from ..domain.review import ReviewState, classify_review_state
from ..domain.scoring import recompute
from ..playbooks.classify import (
    AUTO_TAXONOMY_STATE,
    SUGGESTIONS_STATE,
    load_corrections,
    load_suggestions,
    record_correction,
    resolve_taxonomy,
)
from ..playbooks.evaluate import haystack, rubric_of
from ..profiles.knowledge import dump_pr_taxonomy, pr_taxonomy_path
from ..service import Service
from .api import (
    _repo,
    require_grant,
    require_propose,
    require_view,
    service_of,
    shows_gate,
)
from .auth import User, current_user
from .chat import check_agent

ACTIVE_JOBS = (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING)
NEEDS_REVIEW_STATES = {
    ReviewState.NEW_REVIEW,
    ReviewState.FOLLOWUP_REVIEW,
    ReviewState.APPROVED_NEW_COMMITS,
}


class TaxonomySaveBody(BaseModel):
    categories: list[PrCategoryDef] = Field(min_length=1, max_length=24)
    fallback_id: str = "other"
    fallback_label: str = Field(default="Other", min_length=1, max_length=80)
    grouping_notes: str = Field(default="", max_length=2000)


class ClassifyRunBody(BaseModel):
    mode: Literal["discover", "batch", "all", "reconcile"] = "batch"
    agent: str | None = None
    classify_after: bool = True


class PrClassifyRunBody(BaseModel):
    agent: str | None = None


class PrClassificationOverrideBody(BaseModel):
    category_id: str | None = None
    secondary_categories: list[str] | None = None
    topic_id: str | None = None
    """Set to a topic id to link, empty string ``""`` to detach, or ``None`` to leave unchanged."""
    new_topic_title: str | None = Field(default=None, max_length=120)
    new_topic_summary: str = Field(default="", max_length=600)
    new_topic_issue: int | None = None
    reset: bool = False
    learn: bool = True


class TopicCreateBody(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(default="", max_length=600)
    category_id: str | None = None
    issue_number: int | None = None
    pr_numbers: list[int] = Field(default_factory=list, max_length=50)


class TopicUpdateBody(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    summary: str | None = Field(default=None, max_length=600)
    category_id: str | None = None
    issue_number: int | None = None
    status: Literal["active", "archived"] | None = None
    overlap_warning: str | None = Field(default=None, max_length=400)


class BatchAssignBody(BaseModel):
    numbers: list[int] = Field(min_length=1, max_length=100)
    logins: list[str] = Field(min_length=1, max_length=20)
    role: Literal["owner", "reviewer"] = "reviewer"


def classification_row(
    cls: PrClassification | None,
    taxonomy: PrTaxonomy | None,
    topics: dict[str, PrTopic],
) -> dict[str, Any] | None:
    """Serialize one PR's classification for PR list and detail responses."""
    if cls is None:
        return None
    cat_id = cls.effective_category
    cat_def = taxonomy.category(cat_id) if taxonomy else None
    cat_label = taxonomy.label_for(cat_id) if taxonomy else cat_id
    cat_color = taxonomy.color_for(cat_id) if taxonomy else "slate"
    tid = cls.effective_topic
    tp = topics.get(tid) if tid else None
    secondary = [
        {
            "id": sc,
            "label": taxonomy.label_for(sc) if taxonomy else sc,
            "color": taxonomy.color_for(sc) if taxonomy else "slate",
        }
        for sc in cls.secondary_categories
    ]
    return {
        "category_id": cat_id,
        "category_label": cat_label,
        "category_color": cat_color,
        "secondary_categories": secondary,
        "topic_id": tid,
        "topic_title": tp.title if tp else None,
        "topic_summary": tp.summary if tp else "",
        "topic_overlap": tp.overlap_warning if tp else None,
        "topic_issue": tp.issue_number if tp else None,
        "confidence": cls.confidence,
        "rationale": cls.rationale,
        "by": cls.classified_by,
        "overridden": cls.overridden,
        "override_by": cls.override_by,
        "default_reviewers": list(cat_def.default_reviewers) if cat_def else [],
        "github_label": cat_def.github_label if cat_def else None,
        "updated_at": cls.updated_at.isoformat(),
    }


async def related_prs_for(
    service: Service,
    repo: str,
    number: int,
    *,
    cls: PrClassification | None,
    topics: dict[str, PrTopic],
) -> list[dict[str, Any]]:
    """Open PRs sharing the same task topic or modifying heavily overlapping files."""
    open_prs = await service.store.list_snapshots(repo, open_only=True)
    by_num = {p.number: p for p in open_prs}
    if number not in by_num:
        return []
    all_cls = {c.number: c for c in await service.store.list_pr_classifications(repo)}
    evals = {e.number: e for e in await service.store.list_evaluations(repo)}
    profile = await service.profiles.active(repo)
    ids = service.info.identities | (
        set(profile.people.review_identities) if profile else set()
    )
    own = await service.posted_as_people(repo)

    def _state(pr: Any) -> str:
        if profile is None:
            return "NEW_REVIEW"
        return str(
            classify_review_state(
                pr,
                ids,
                profile.comments.legacy_markers,
                profile.scope.include_drafts,
                own_actions=own,
            ).state
        )

    overlaps = detect_path_overlap(open_prs)
    overlap_map = {
        other: (score, shared) for other, score, shared in overlaps.get(number, [])
    }
    tid = cls.effective_topic if cls else None
    seen: set[int] = set()
    out: list[dict[str, Any]] = []

    if tid:
        for other_num, other_cls in all_cls.items():
            if other_num == number or other_num not in by_num:
                continue
            if other_cls.effective_topic != tid:
                continue
            other = by_num[other_num]
            ev = evals.get(other_num)
            ov = overlap_map.get(other_num)
            out.append(
                {
                    "repo": repo,
                    "number": other_num,
                    "title": other.title,
                    "author": other.author,
                    "url": other.url,
                    "review_state": _state(other),
                    "tier": ev.tier if ev else None,
                    "relation": "same_topic",
                    "topic_title": topics[tid].title if tid in topics else tid,
                    "overlap_score": ov[0] if ov else None,
                    "shared_paths": ov[1] if ov else [],
                }
            )
            seen.add(other_num)

    for other_num, score, shared in overlaps.get(number, []):
        if other_num in seen or other_num not in by_num:
            continue
        other = by_num[other_num]
        ev = evals.get(other_num)
        other_cls = all_cls.get(other_num)
        out.append(
            {
                "repo": repo,
                "number": other_num,
                "title": other.title,
                "author": other.author,
                "url": other.url,
                "review_state": _state(other),
                "tier": ev.tier if ev else None,
                "relation": "file_overlap",
                "category_id": other_cls.effective_category if other_cls else None,
                "overlap_score": score,
                "shared_paths": shared,
            }
        )
        seen.add(other_num)

    return out[:12]


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.get("/repos/{repo:path}/taxonomy")
    async def get_taxonomy(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        profile = await service.profiles.active(repo)
        gate = await shows_gate(service, user, repo, profile) if profile else None
        taxonomy, source = await resolve_taxonomy(
            service.knowledge, service.store, repo
        )
        suggestions = await load_suggestions(service.store, repo)
        corrections = await load_corrections(service.store, repo)
        open_prs = await service.store.list_snapshots(repo, open_only=True)
        cls_map = {
            c.number: c for c in await service.store.list_pr_classifications(repo)
        }
        evals = {e.number: e for e in await service.store.list_evaluations(repo)}
        topics_list = await service.store.list_pr_topics(repo, active_only=True)
        topics_by_id = {tp.id: tp for tp in topics_list}
        ids = service.info.identities | (
            set(profile.people.review_identities) if profile else set()
        )
        own = await service.posted_as_people(repo)
        now = service.a.clock.now()

        # Per-category and per-topic live rollups across open PRs
        cat_stats: dict[str, dict[str, Any]] = {}
        topic_members: dict[str, list[dict[str, Any]]] = {}
        unclassified = 0

        if taxonomy:
            for cid in taxonomy.order():
                cat_def = taxonomy.category(cid)
                cat_stats[cid] = {
                    "id": cid,
                    "label": taxonomy.label_for(cid),
                    "color": taxonomy.color_for(cid),
                    "description": cat_def.description if cat_def else "",
                    "default_reviewers": list(cat_def.default_reviewers)
                    if cat_def
                    else [],
                    "github_label": cat_def.github_label if cat_def else None,
                    "total": 0,
                    "needs_review": 0,
                    "p0_p1": 0,
                    "age_days_sum": 0.0,
                    "aged_count": 0,
                    "topic_counts": {},
                }

        for pr in open_prs:
            cls = cls_map.get(pr.number)
            ev = evals.get(pr.number)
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
            needs_rev = rstate in NEEDS_REVIEW_STATES
            high_prio = bool(ev and ev.tier in ("P0", "P1"))
            age_days = (
                max(0.0, (now - pr.created_at).total_seconds() / 86400.0)
                if pr.created_at
                else None
            )
            if cls is None:
                unclassified += 1
                continue
            cid = cls.effective_category
            if cid not in cat_stats:
                cat_stats[cid] = {
                    "id": cid,
                    "label": taxonomy.label_for(cid) if taxonomy else cid,
                    "color": taxonomy.color_for(cid) if taxonomy else "slate",
                    "description": "",
                    "default_reviewers": [],
                    "github_label": None,
                    "total": 0,
                    "needs_review": 0,
                    "p0_p1": 0,
                    "age_days_sum": 0.0,
                    "aged_count": 0,
                    "topic_counts": {},
                }
            bucket = cat_stats[cid]
            bucket["total"] += 1
            if needs_rev:
                bucket["needs_review"] += 1
            if high_prio:
                bucket["p0_p1"] += 1
            if age_days is not None:
                bucket["age_days_sum"] += age_days
                bucket["aged_count"] += 1
            tid = cls.effective_topic
            if tid and tid in topics_by_id:
                bucket["topic_counts"][tid] = bucket["topic_counts"].get(tid, 0) + 1
                topic_members.setdefault(tid, []).append(
                    {
                        "number": pr.number,
                        "title": pr.title,
                        "author": pr.author,
                        "needs_review": needs_rev,
                        "high_prio": high_prio,
                    }
                )

        stats_out: list[dict[str, Any]] = []
        for b in cat_stats.values():
            top_topics = sorted(
                b["topic_counts"].items(), key=lambda kv: (-kv[1], kv[0])
            )[:3]
            stats_out.append(
                {
                    "id": b["id"],
                    "label": b["label"],
                    "color": b["color"],
                    "description": b["description"],
                    "default_reviewers": b["default_reviewers"],
                    "github_label": b["github_label"],
                    "total": b["total"],
                    "needs_review": b["needs_review"],
                    "p0_p1": b["p0_p1"],
                    "avg_age_days": round(b["age_days_sum"] / b["aged_count"], 1)
                    if b["aged_count"]
                    else None,
                    "top_topics": [
                        {
                            "id": tid,
                            "title": topics_by_id[tid].title,
                            "count": cnt,
                            "overlap": bool(topics_by_id[tid].overlap_warning),
                        }
                        for tid, cnt in top_topics
                        if tid in topics_by_id
                    ],
                }
            )

        topics_out = []
        for tp in topics_list:
            mems = topic_members.get(tp.id, [])
            if not mems and tp.source != "human":
                continue
            topics_out.append(
                {
                    **tp.model_dump(mode="json"),
                    "category_label": taxonomy.label_for(tp.category_id)
                    if taxonomy and tp.category_id
                    else tp.category_id,
                    "category_color": taxonomy.color_for(tp.category_id)
                    if taxonomy and tp.category_id
                    else "slate",
                    "pr_numbers": [m["number"] for m in mems],
                    "pr_count": len(mems),
                    "needs_review": sum(1 for m in mems if m["needs_review"]),
                    "p0_p1": sum(1 for m in mems if m["high_prio"]),
                }
            )
        topics_out.sort(
            key=lambda x: (
                0 if x["overlap_warning"] else 1,
                -x["pr_count"],
                -x["needs_review"],
                x["title"].lower(),
            )
        )

        # Active classify job if any
        active_jobs = await service.store.list_jobs(
            list(ACTIVE_JOBS), repo=repo, playbooks=["classify"], limit=5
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

        return {
            "repo": repo,
            "source": source,
            "taxonomy": taxonomy.model_dump(mode="json") if taxonomy else None,
            "can_configure": bool(gate and gate.allowed),
            "gate": {
                "allowed": gate.allowed,
                "reason": gate.reason,
                "required": gate.required,
            }
            if gate
            else None,
            "stats": stats_out,
            "topics": topics_out,
            "suggestions": [s.model_dump(mode="json") for s in suggestions],
            "corrections_count": len(corrections),
            "unclassified_count": unclassified,
            "total_open": len(open_prs),
            "active_job": active_job,
        }

    @r.put("/repos/{repo:path}/taxonomy")
    async def save_taxonomy(
        request: Request,
        repo: str,
        body: TaxonomySaveBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Save or propose a repository's PR taxonomy in ``knowledge/pr_taxonomy.yaml``."""
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        seen: set[str] = set()
        deduped: list[PrCategoryDef] = []
        for c in body.categories:
            if c.id == body.fallback_id or c.id in seen:
                continue
            seen.add(c.id)
            deduped.append(c)
        if not deduped:
            raise HTTPException(422, "at least one non-fallback category is required")

        taxonomy = PrTaxonomy(
            categories=deduped,
            fallback_id=slugify(body.fallback_id, fallback="other"),
            fallback_label=body.fallback_label.strip() or "Other",
            grouping_notes=body.grouping_notes.strip(),
            updated_at=service.a.clock.now(),
            updated_by=user.login,
        )
        decision = await service.gate.check(repo, user.login, profile, person=True)
        path = pr_taxonomy_path(repo)
        change = MemoryChange(
            tier=Tier.T2,
            title=f"Update PR taxonomy for {repo}",
            description=f"{len(deduped)} categories saved by @{user.login}.",
            files={path: dump_pr_taxonomy(taxonomy)},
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
        if applied:
            await service.store.set_state(SUGGESTIONS_STATE.format(repo=repo), [])
            await service.store.set_state(AUTO_TAXONOMY_STATE.format(repo=repo), None)
        await service.store.add_audit(
            AuditEntry(
                kind="taxonomy",
                repo=repo,
                actor=user.login,
                summary=f"{'saved' if applied else 'proposed'} PR taxonomy ({len(deduped)} categories)",
                data={"change": change.id, "applied": applied},
            )
        )
        return {
            "applied": applied,
            "reason": "" if applied else decision.reason,
            "change": fresh.model_dump(mode="json") if fresh else None,
            "taxonomy": taxonomy.model_dump(mode="json"),
        }

    @r.post("/repos/{repo:path}/classify")
    async def trigger_classify(
        request: Request,
        repo: str,
        body: ClassifyRunBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Start taxonomy discovery, batch classification, or full topic reconciliation."""
        service = service_of(request)
        repo = _repo(repo)
        await require_grant(service, user, repo, Grant.SCORE, "classify pull requests")
        chosen = await check_agent(service, body.agent, user.login)
        cmd = (
            "classify_discover"
            if body.mode == "discover"
            else "classify_reconcile"
            if body.mode == "reconcile"
            else "classify_batch"
        )
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            source=f"dashboard:{user.login}",
            payload={
                "command": cmd,
                "mode": body.mode,
                "by": user.login,
                "agent": chosen,
                "classify_after": body.classify_after,
            },
        )
        await service.bus.publish(event)
        return {"run": body.mode, "event": event.id, "agent": chosen}

    @r.post("/prs/{repo:path}/{number:int}/classify")
    async def trigger_pr_classify(
        request: Request,
        repo: str,
        number: int,
        body: PrClassifyRunBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_grant(service, user, repo, Grant.SCORE, "classify pull requests")
        chosen = await check_agent(service, body.agent, user.login)
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            source=f"dashboard:{user.login}",
            payload={
                "command": "classify",
                "mode": "single",
                "by": user.login,
                "agent": chosen,
            },
        )
        await service.bus.publish(event)
        return {"run": "single", "event": event.id, "agent": chosen}

    @r.put("/prs/{repo:path}/{number:int}/classification")
    async def override_pr_classification(
        request: Request,
        repo: str,
        number: int,
        body: PrClassificationOverrideBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Manually override a PR's category or task topic, recording a learned correction."""
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        taxonomy, _ = await resolve_taxonomy(service.knowledge, service.store, repo)
        existing = await service.store.get_pr_classification(repo, number)
        now = service.a.clock.now()

        if body.reset:
            if existing is None:
                return {"classification": None}
            updated = existing.model_copy(
                update={
                    "category_override": None,
                    "topic_override": None,
                    "override_by": None,
                    "override_at": None,
                    "updated_at": now,
                }
            )
            await service.store.save_pr_classification(updated)
            topics = {
                tp.id: tp
                for tp in await service.store.list_pr_topics(repo, active_only=True)
            }
            await service.bus.publish(
                Event(kind=EventKind.PR_REFRESHED, repo=repo, number=number)
            )
            return {"classification": classification_row(updated, taxonomy, topics)}

        cat_override = existing.category_override if existing else None
        if body.category_id is not None:
            if taxonomy and body.category_id not in taxonomy.valid_ids():
                raise HTTPException(
                    422, f"unknown category {body.category_id!r} for {repo}"
                )
            cat_override = body.category_id

        topic_override = existing.topic_override if existing else None
        if body.new_topic_title and body.new_topic_title.strip():
            tid = slugify(body.new_topic_title, fallback=f"task_{number}")
            new_tp = PrTopic(
                repo=repo,
                id=tid,
                title=body.new_topic_title.strip(),
                summary=body.new_topic_summary.strip(),
                category_id=cat_override
                or (existing.effective_category if existing else None),
                issue_number=body.new_topic_issue,
                status="active",
                source="human",
                updated_at=now,
            )
            await service.store.save_pr_topic(new_tp)
            topic_override = tid
        elif body.topic_id is not None:
            if body.topic_id == DETACHED_TOPIC:
                topic_override = DETACHED_TOPIC
            else:
                tp = await service.store.get_pr_topic(repo, body.topic_id)
                if tp is None:
                    raise HTTPException(404, f"topic {body.topic_id!r} not found")
                topic_override = tp.id

        sec = (
            body.secondary_categories[:2]
            if body.secondary_categories is not None
            else (existing.secondary_categories if existing else [])
        )
        base_cat = existing.category_id if existing else (cat_override or "other")
        updated = PrClassification(
            repo=repo,
            number=number,
            category_id=base_cat,
            secondary_categories=sec,
            topic_id=existing.topic_id if existing else None,
            confidence="high",
            rationale=existing.rationale if existing else "",
            classified_sha=pr.head_sha,
            classified_title=pr.title,
            classified_dirs=top_directories(pr, depth=2, limit=6),
            classified_by=existing.classified_by if existing else "human",
            category_override=cat_override,
            topic_override=topic_override,
            override_by=user.login,
            override_at=now,
            updated_at=now,
        )
        await service.store.save_pr_classification(updated)

        # Record human correction when changing an agent-assigned category
        if (
            body.learn
            and body.category_id is not None
            and existing is not None
            and existing.classified_by == "agent"
            and body.category_id != existing.category_id
        ):
            await record_correction(
                service.store,
                repo,
                ClassificationCorrection(
                    number=number,
                    title=pr.title,
                    top_paths=top_directories(pr, depth=3, limit=5),
                    from_category=existing.category_id,
                    to_category=body.category_id,
                    by=user.login,
                    at=now,
                ),
            )

        # Recompute stage-goal priority boost if PR already has an evaluation
        profile = await service.profiles.active(repo)
        topics = {
            tp.id: tp
            for tp in await service.store.list_pr_topics(repo, active_only=True)
        }
        if profile and profile.priority.enabled:
            ev = await service.store.get_evaluation(repo, number)
            if ev is not None:
                goals = await service.knowledge.stage_goals(repo, profile)
                if any(g.is_live(now) for g in goals):
                    tp = (
                        topics.get(updated.effective_topic)
                        if updated.effective_topic
                        else None
                    )
                    extra = " ".join(
                        p
                        for p in [
                            updated.effective_category,
                            taxonomy.label_for(updated.effective_category)
                            if taxonomy
                            else "",
                            tp.title if tp else "",
                        ]
                        if p
                    )
                    rstate = classify_review_state(
                        pr,
                        service.info.identities | set(profile.people.review_identities),
                        profile.comments.legacy_markers,
                        profile.scope.include_drafts,
                        own_actions=await service.posted_as_people(repo),
                    ).state
                    recomputed = recompute(
                        ev,
                        rubric_of(profile),
                        goals,
                        haystack(pr, ev, str(rstate), extra),
                        now,
                    )
                    await service.store.save_evaluation(recomputed)

        await service.store.add_audit(
            AuditEntry(
                kind="classify_override",
                repo=repo,
                number=number,
                actor=user.login,
                summary=f"set classification to {updated.effective_category}"
                + (
                    f" / topic {updated.effective_topic}"
                    if updated.effective_topic
                    else ""
                ),
            )
        )
        await service.bus.publish(
            Event(kind=EventKind.PR_REFRESHED, repo=repo, number=number)
        )
        return {"classification": classification_row(updated, taxonomy, topics)}

    @r.post("/prs/{repo:path}/{number:int}/classification/propose-label")
    async def propose_category_label(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Propose applying the GitHub label mapped to this PR's category via the policy pipeline."""
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        taxonomy, _ = await resolve_taxonomy(service.knowledge, service.store, repo)
        cls = await service.store.get_pr_classification(repo, number)
        if taxonomy is None or cls is None:
            raise HTTPException(404, "PR has no classification yet")
        cat = taxonomy.category(cls.effective_category)
        if cat is None or not cat.github_label:
            raise HTTPException(
                422, f"category {cls.effective_category!r} has no mapped GitHub label"
            )
        if cat.github_label in pr.labels:
            return {"status": "already_labeled", "label": cat.github_label}
        action = make_action(
            ActionKind.LABEL_APPLY,
            repo,
            LabelPayload(labels=[cat.github_label]),
            number=number,
            head_sha=pr.head_sha,
            discriminator=f"category:{cat.id}:{cat.github_label}",
            rationale=f"PR classified as {cat.label} ({cat.id}); proposed by @{user.login}",
        )
        rec = await service.pipeline.submit(action)
        await service.actuator.drain()
        return {
            "status": rec.status,
            "action_id": rec.action.id,
            "label": cat.github_label,
        }

    @r.post("/repos/{repo:path}/topics")
    async def create_topic(
        request: Request,
        repo: str,
        body: TopicCreateBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        now = service.a.clock.now()
        tid = slugify(body.title, fallback="topic")
        tp = PrTopic(
            repo=repo,
            id=tid,
            title=body.title.strip(),
            summary=body.summary.strip(),
            category_id=body.category_id,
            issue_number=body.issue_number,
            status="active",
            source="human",
            updated_at=now,
        )
        await service.store.save_pr_topic(tp)
        for num in body.pr_numbers:
            cls = await service.store.get_pr_classification(repo, num)
            if cls is None:
                cls = PrClassification(
                    repo=repo,
                    number=num,
                    category_id=body.category_id or "other",
                    classified_by="human",
                    topic_override=tid,
                    override_by=user.login,
                    override_at=now,
                    updated_at=now,
                )
            else:
                cls = cls.model_copy(
                    update={
                        "topic_override": tid,
                        "override_by": user.login,
                        "override_at": now,
                        "updated_at": now,
                    }
                )
            await service.store.save_pr_classification(cls)
        return {"topic": tp.model_dump(mode="json")}

    @r.patch("/repos/{repo:path}/topics/{topic_id}")
    async def update_topic(
        request: Request,
        repo: str,
        topic_id: str,
        body: TopicUpdateBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        tp = await service.store.get_pr_topic(repo, topic_id)
        if tp is None:
            raise HTTPException(404, f"topic {topic_id!r} not found")
        updates: dict[str, Any] = {"updated_at": service.a.clock.now()}
        if body.title is not None:
            updates["title"] = body.title.strip()
            updates["source"] = "human"
        if body.summary is not None:
            updates["summary"] = body.summary.strip()
        if body.category_id is not None:
            updates["category_id"] = body.category_id or None
        if body.issue_number is not None:
            updates["issue_number"] = body.issue_number or None
        if body.status is not None:
            updates["status"] = body.status
        if body.overlap_warning is not None:
            updates["overlap_warning"] = body.overlap_warning.strip() or None
        updated = tp.model_copy(update=updates)
        await service.store.save_pr_topic(updated)
        return {"topic": updated.model_dump(mode="json")}

    @r.delete("/repos/{repo:path}/topics/{topic_id}")
    async def delete_topic(
        request: Request,
        repo: str,
        topic_id: str,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await service.store.delete_pr_topic(repo, topic_id)
        for cls in await service.store.list_pr_classifications(repo):
            if cls.topic_id == topic_id or cls.topic_override == topic_id:
                await service.store.save_pr_classification(
                    cls.model_copy(
                        update={
                            "topic_id": None
                            if cls.topic_id == topic_id
                            else cls.topic_id,
                            "topic_override": None
                            if cls.topic_override == topic_id
                            else cls.topic_override,
                        }
                    )
                )
        return {"deleted": topic_id}

    @r.post("/repos/{repo:path}/classify/assign-reviewers")
    async def batch_assign_reviewers(
        request: Request,
        repo: str,
        body: BatchAssignBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Batch-assign reviewers or owners to a group of PRs (e.g. an entire category)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_grant(
            service, user, repo, Grant.PR_ASSIGN, "assign owners and reviewers"
        )
        logins: list[str] = []
        for raw in body.logins:
            login = raw.strip().lstrip("@")
            if not login:
                continue
            if not (await service.a.forge.get_permission(repo, login)).at_least(
                Permission.READ
            ):
                raise HTTPException(422, f"{login} is not a user who can see {repo}")
            if login.lower() not in {x.lower() for x in logins}:
                logins.append(login)
        if not logins:
            raise HTTPException(422, "no valid logins provided")
        assigned = 0
        for num in body.numbers:
            if await service.store.get_snapshot(repo, num) is None:
                continue
            for login in logins:
                await service.store.add_assignee(
                    PrAssignee(
                        repo=repo,
                        number=num,
                        login=login,
                        role=body.role,
                        kind="assigned",
                        by=user.login,
                    )
                )
            assigned += 1
        await service.store.add_audit(
            AuditEntry(
                kind="assign",
                repo=repo,
                actor=user.login,
                summary=f"batch-assigned {', '.join(logins)} as {body.role} on {assigned} PRs",
                data={"numbers": body.numbers, "logins": logins, "role": body.role},
            )
        )
        return {"assigned": assigned, "logins": logins, "role": body.role}

    return r
