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
from ..domain.dispatch import (
    MemberDispatchProfile,
    build_digest_action_items,
    build_feishu_digest_card,
    build_feishu_personal_progress_card,
    category_reviewers_for,
    compute_dispatch_radar,
    compute_module_affinities,
    compute_my_desk,
    compute_pr_court,
    compute_team_workload,
    recommend_assignees,
)
from ..domain.events import Event, EventKind
from ..domain.feishu_prefs import (
    FeishuUserPrefs,
    build_feishu_test_dm_card,
    feishu_user_prefs_key,
    parse_feishu_user_prefs,
    pref_is_zh,
)
from ..domain.ids import new_id
from ..domain.issue_tasks import TaskUpdateOp, apply_task_updates
from ..domain.issues import is_tracking_issue
from ..domain.mainlines import (
    FEISHU_SECRETS,
    AlignmentKind,
    FeishuSignal,
    FeishuSourceConfig,
    FeishuSourceRole,
    FocusRatio,
    Mainline,
    MainlineRoadmap,
    PrMainlineMatch,
    classify_feishu_error,
    infer_feishu_signals,
    parse_feishu_url,
    reconcile_roadmap,
    render_feishu_doc_feedback,
)
from ..domain.memory import MemoryChange, MemoryChangeState, Tier
from ..domain.pr_taxonomy import slugify
from ..domain.records import AuditEntry, JobStatus
from ..domain.review import ReviewState, classify_review_state
from ..domain.run_ci import has_failing_ci
from ..domain.secrets import redact_secrets
from ..playbooks.classify import resolve_taxonomy
from ..playbooks.dispatch_plan import load_digest_config, load_scrum_tracked_prs
from ..playbooks.mainline_sync import (
    LAST_DOC_DIGEST_STATE,
    LAST_PLAN_DIGEST_STATE,
    LAST_SYNC_STATE,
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
from .feishu_access import (
    invalidate_feishu_group_cache,
    is_protected_feishu_open_id_change,
    is_service_manager,
    require_feishu_access,
)

ACTIVE_JOBS = (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING)
NEEDS_REVIEW_STATES = {
    ReviewState.NEW_REVIEW,
    ReviewState.FOLLOWUP_REVIEW,
    ReviewState.APPROVED_NEW_COMMITS,
}


FEEDBACK_CFG_STATE = "feishu_feedback_cfg:{repo}"
WRITEBACK_STATE = "feishu_writeback:{repo}"


class FeishuTestBody(BaseModel):
    send_test_card: bool = False
    chat_id: str | None = None


class MyFeishuSettingsBody(BaseModel):
    feishu_open_id: str | None = Field(default=None, max_length=120)
    prefs: FeishuUserPrefs | None = None


class MainlinesSaveBody(BaseModel):
    sources: list[FeishuSourceConfig] = Field(default_factory=list, max_length=20)
    mainlines: list[Mainline] = Field(default_factory=list, max_length=20)
    notes: str = Field(default="", max_length=2000)


class SourceProbeBody(BaseModel):
    url: str = Field(min_length=1, max_length=500)


class SourceAddBody(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=1, max_length=500)
    role: FeishuSourceRole = "roadmap"
    signals: list[FeishuSignal] = Field(default_factory=list, max_length=3)
    write_back: bool = False
    sync_now: bool = False


class SourceUpdateBody(BaseModel):
    signals: list[FeishuSignal] | None = None
    write_back: bool | None = None
    enabled: bool | None = None


class FeedbackSettingsBody(BaseModel):
    auto_writeback: bool = False
    notify_users_on_assign: bool = True


class FeishuFeedbackBody(BaseModel):
    write_docs: bool = True
    notify_users: bool = False
    notify_group: bool = False
    source_ids: list[str] | None = None
    logins: list[str] | None = None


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


async def load_feedback_settings(service: Service, repo: str) -> dict[str, Any]:
    raw = await service.store.get_state(FEEDBACK_CFG_STATE.format(repo=repo))
    cfg = raw if isinstance(raw, dict) else {}
    wb_raw = await service.store.get_state(WRITEBACK_STATE.format(repo=repo))
    writebacks = wb_raw if isinstance(wb_raw, dict) else {}
    return {
        "auto_writeback": bool(cfg.get("auto_writeback", False)),
        "notify_users_on_assign": bool(cfg.get("notify_users_on_assign", True)),
        "last_feedback_at": cfg.get("last_feedback_at"),
        "writebacks": writebacks,
    }


async def _collect_emergent_tasks(
    service: Service,
    repo: str,
    roadmap: MainlineRoadmap | None,
    open_prs: list[Any],
    cls_map: dict[int, Any],
) -> list[dict[str, Any]]:
    """Return active multi-PR task topics not already linked to a planned deliverable."""
    linked_topics: set[str] = set()
    linked_prs: set[int] = set()
    if roadmap:
        for ml in roadmap.mainlines:
            for d in ml.deliverables:
                linked_topics.update(d.linked_topics)
                linked_prs.update(d.linked_prs)
    taxonomy, _ = await resolve_taxonomy(service.knowledge, service.store, repo)
    cat_by_id = {c.id: c for c in taxonomy.categories} if taxonomy else {}
    pr_by_num = {p.number: p for p in open_prs}
    topics = await service.store.list_pr_topics(repo)
    out: list[dict[str, Any]] = []
    for tp in topics:
        if tp.id in linked_topics or tp.status == "archived":
            continue
        nums = sorted(
            n
            for n, c in cls_map.items()
            if c.effective_topic == tp.id and n in pr_by_num
        )
        if not nums:
            continue
        if len(nums) < 2 and not tp.overlap_warning and tp.source != "human":
            continue
        if all(n in linked_prs for n in nums):
            continue
        cat_id = tp.category_id or cls_map[nums[0]].effective_category
        cat = cat_by_id.get(cat_id)
        out.append(
            {
                "id": tp.id,
                "title": tp.title,
                "summary": tp.summary,
                "category_id": cat_id,
                "category_label": cat.label if cat else cat_id,
                "category_color": cat.color if cat else "slate",
                "pr_numbers": nums,
                "prs": [
                    {
                        "number": n,
                        "title": pr_by_num[n].title,
                        "author": pr_by_num[n].author,
                    }
                    for n in nums
                ],
                "overlap_warning": tp.overlap_warning,
            }
        )
    out.sort(key=lambda item: (-len(item["pr_numbers"]), item["title"]))
    return out


async def execute_feishu_feedback(
    service: Service,
    repo: str,
    *,
    write_docs: bool = True,
    notify_users: bool = False,
    notify_group: bool = False,
    source_ids: list[str] | None = None,
    target_logins: list[str] | None = None,
) -> dict[str, Any]:
    """Push reconciled GitHub progress back to Feishu documents, users, and/or group."""
    if service.a.feishu is None:
        return {
            "docs_updated": [],
            "doc_errors": ["Feishu adapter is not enabled on this host"],
            "users_notified": [],
            "group_sent": False,
        }

    now = service.a.clock.now()
    profile = await service.profiles.active(repo)
    roadmap = await service.knowledge.mainlines(repo)
    open_prs = await service.store.list_snapshots(repo, open_only=True)
    all_prs = await service.store.list_snapshots(repo, open_only=False)
    open_issues = await service.store.list_issue_snapshots(repo, open_only=True)
    cls_map = {c.number: c for c in await service.store.list_pr_classifications(repo)}
    alignments = await load_alignments(service.store, repo)
    pr_assignees = await service.store.list_assignees(repo)
    issue_assignees = await service.store.list_issue_assignees(repo)
    dispatch_profiles = await service.store.list_member_dispatch(repo)
    aliases = await service.store.list_aliases()
    pr_evals = {e.number: e for e in await service.store.list_evaluations(repo)}
    issue_evals = {
        e.number: e for e in await service.store.list_issue_evaluations(repo)
    }
    taxonomy, _ = await resolve_taxonomy(service.knowledge, service.store, repo)
    gov_loaded = await service.governance.load(repo)
    governance = gov_loaded.governance if gov_loaded else None

    ids = service.info.identities | (
        set(profile.people.review_identities) if profile else set()
    )
    own = await service.posted_as_people(repo)
    by_pr: dict[int, list[Any]] = {}
    for a in pr_assignees:
        by_pr.setdefault(a.number, []).append(a)

    needs_review_nums: set[int] = set()
    failing_ci_nums: set[int] = set()
    courts = {}
    court_counts = {"triage": 0, "reviewer": 0, "author": 0, "ci": 0, "merge": 0}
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
        cs = compute_pr_court(
            pr,
            review_state=rstate,
            assignees=by_pr.get(pr.number, []),
            tier=ev.tier if ev else None,
            critical_path=bool(match and match.alignment == "critical_path"),
            ci_failed=ci_fail,
            now=now,
        )
        courts[pr.number] = cs
        court_counts[cs.court] += 1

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
    merged_by_owner: dict[str, list[str]] = {}
    if roadmap and reconciled:
        for ml in roadmap.mainlines:
            for d in ml.deliverables:
                prog = reconciled.deliverable_progress.get(d.id)
                if prog is None:
                    continue
                item = {
                    "mainline_title": ml.title,
                    "deliverable_title": d.title,
                    "stage": prog.stage,
                    "open_prs": prog.open_prs,
                    "failing_prs": prog.failing_prs,
                    "merged_prs": prog.merged_prs,
                    "drift": prog.drift,
                }
                if prog.stage == "gap":
                    gaps.append(item)
                if prog.drift:
                    drifts.append(item)
                if prog.stage == "blocked" or (
                    d.critical_path and prog.stage in ("gap", "blocked")
                ):
                    blockers.append(item)
                if prog.stage == "done" and d.owner:
                    merged_by_owner.setdefault(d.owner.lower(), []).append(d.title)

    emergent_tasks = await _collect_emergent_tasks(
        service, repo, roadmap, open_prs, cls_map
    )
    workloads = compute_team_workload(
        governance=governance,
        aliases=aliases,
        dispatch_profiles=dispatch_profiles,
        open_pr_nums={p.number for p in open_prs},
        open_issue_nums={i.number for i in open_issues},
        pr_assignees=pr_assignees,
        issue_assignees=issue_assignees,
        courts=courts,
        now=now,
    )

    digest_cfg = await load_digest_config(service.store, repo)
    lang = str(digest_cfg.get("language") or "zh")
    affinity = compute_module_affinities(
        all_prs, pr_assignees=pr_assignees, classifications=cls_map, now=now
    )
    unstaffed_prs: list[dict[str, Any]] = []
    pr_suggestions: dict[int, list[Any]] = {}
    for pr in open_prs:
        if pr.is_draft or by_pr.get(pr.number):
            continue
        cls = cls_map.get(pr.number)
        match = alignments.get(pr.number)
        ml = (
            roadmap.mainline(match.mainline_id)
            if roadmap and match and match.mainline_id
            else None
        )
        sugs = recommend_assignees(
            workloads=workloads,
            paths=[f.path for f in pr.files],
            title=pr.title,
            exclude_logins={pr.author},
            category_reviewers=category_reviewers_for(taxonomy, cls),
            mainline_owner=ml.owner if ml else None,
            affinity=affinity,
            category_id=cls.effective_category if cls else None,
            language=lang,
        )
        pr_suggestions[pr.number] = sugs
        cs = courts[pr.number]
        unstaffed_prs.append(
            {
                "number": pr.number,
                "title": pr.title,
                "waiting_hours": cs.waiting_hours,
                "mainline": {"mainline_title": ml.title} if ml else None,
                "category_label": cls.effective_category if cls else None,
                "suggestions": [s.model_dump(mode="json") for s in sugs],
            }
        )

    base_url = (service.settings.base_url or "").rstrip("/")
    dash_url = f"{base_url}/roadmap?repo={repo}" if base_url else ""

    docs_updated: list[dict[str, Any]] = []
    doc_errors: list[str] = []
    if write_docs and roadmap:
        wanted = set(source_ids) if source_ids is not None else None
        wb_raw = await service.store.get_state(WRITEBACK_STATE.format(repo=repo))
        wb_map: dict[str, Any] = dict(wb_raw) if isinstance(wb_raw, dict) else {}
        for src in roadmap.sources:
            if wanted is not None:
                if src.id not in wanted:
                    continue
            elif not (src.enabled and src.write_back):
                continue
            ref = parse_feishu_url(src.url)
            if ref is None:
                doc_errors.append(f"{src.title}: invalid Feishu URL")
                continue
            md, rows = render_feishu_doc_feedback(
                repo,
                signals=src.effective_signals(),
                summaries=reconciled.summaries if reconciled else [],
                roadmap=roadmap,
                deliverable_progress=reconciled.deliverable_progress
                if reconciled
                else {},
                gaps=gaps,
                drifts=drifts,
                blockers=blockers,
                unstaffed_prs=unstaffed_prs,
                workloads=[w.model_dump(mode="json") for w in workloads],
                emergent_tasks=emergent_tasks,
                updated_at_iso=now.isoformat(),
                language=lang,
            )
            prev_bid = (wb_map.get(src.id) or {}).get(
                "sync_block_id"
            ) or src.sync_block_id
            try:
                res = await service.a.feishu.write_doc_feedback(
                    ref,
                    title=f"{src.title} 实时进展",
                    markdown=md,
                    rows=rows,
                    sync_block_id=prev_bid,
                )
                wb_map[src.id] = {
                    "at": now.isoformat(),
                    "sync_block_id": res.get("sync_block_id") or prev_bid,
                    "updated_rows": res.get("updated_rows", len(rows)),
                    "kind": res.get("kind", ref.kind),
                }
                docs_updated.append(
                    {
                        "id": src.id,
                        "title": src.title,
                        "kind": res.get("kind", ref.kind),
                        "updated_rows": res.get("updated_rows", len(rows)),
                    }
                )
            except Exception as exc:
                msg, _ = redact_secrets(str(exc))
                doc_errors.append(f"{src.title}: {msg}")
        await service.store.set_state(WRITEBACK_STATE.format(repo=repo), wb_map)

    users_notified: list[str] = []
    if notify_users:
        wanted_logins = (
            {x.lower() for x in target_logins} if target_logins is not None else None
        )
        for w in workloads:
            if not w.feishu_open_id:
                continue
            if wanted_logins is not None and w.login.lower() not in wanted_logins:
                continue
            desk = compute_my_desk(
                login=w.login,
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
            merged_titles = merged_by_owner.get(w.login.lower(), [])
            if (
                wanted_logins is None
                and not desk.blocking_others
                and not desk.my_prs_need_action
                and not merged_titles
            ):
                continue
            card = build_feishu_personal_progress_card(
                repo,
                login=w.login,
                desk=desk,
                merged_deliverables=merged_titles,
                dashboard_url=dash_url,
                language=lang,
            )
            try:
                if await service.a.feishu.send_user_card(w.feishu_open_id, card):
                    users_notified.append(w.login)
            except Exception as exc:
                msg, _ = redact_secrets(str(exc))
                doc_errors.append(f"@{w.login}: {msg}")

    group_sent = False
    if notify_group:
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
            pr_suggestions=pr_suggestions,
            issue_suggestions={},
            now=now,
        )
        fr = (
            reconciled.focus_ratio
            if reconciled
            else FocusRatio(off_track=len(open_prs), total_open=len(open_prs))
        )
        feishu_ids = {
            p.login: p.feishu_open_id
            for p in dispatch_profiles
            if (p.feishu_open_id or "").strip()
        }
        tracked_prs = await load_scrum_tracked_prs(
            service.store, repo, roadmap, open_prs
        )
        action_items, suggestions = build_digest_action_items(
            open_prs=open_prs,
            courts=courts,
            pr_suggestions=pr_suggestions,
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
        card = build_feishu_digest_card(
            repo,
            focus_ratio=fr,
            summaries=reconciled.summaries if reconciled else [],
            court_counts=court_counts,
            sla_alerts=sla_alerts,
            gaps_count=len(gaps),
            action_items=action_items,
            suggestions=suggestions,
            dashboard_url=dash_url,
            language=lang,
        )
        try:
            group_sent = await service.a.feishu.send_card(
                card, chat_id=digest_cfg.get("chat_id") or None
            )
        except Exception as exc:
            msg, _ = redact_secrets(str(exc))
            doc_errors.append(f"group: {msg}")

    raw_cfg = await service.store.get_state(FEEDBACK_CFG_STATE.format(repo=repo))
    next_cfg = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
    next_cfg["last_feedback_at"] = now.isoformat()
    await service.store.set_state(FEEDBACK_CFG_STATE.format(repo=repo), next_cfg)

    return {
        "docs_updated": docs_updated,
        "doc_errors": doc_errors,
        "users_notified": users_notified,
        "group_sent": group_sent,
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
        await require_feishu_access(service, user)
        gate = await shows_owner(service, user.login)
        if service.a.secrets is not None:
            by_name = {
                s.name: s.model_dump(mode="json")
                for s in await service.a.secrets.describe(list(FEISHU_SECRETS))
            }
            secrets = [
                by_name.get(
                    name, {"name": name, "configured": False, "source": "missing"}
                )
                for name in FEISHU_SECRETS
            ]
        else:
            secrets = [
                {"name": name, "configured": False, "source": "missing"}
                for name in FEISHU_SECRETS
            ]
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

    @r.get("/settings/feishu/me")
    async def my_feishu_settings(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Signed-in user's own Feishu identity association and notification preferences."""
        service = service_of(request)
        await require_feishu_access(service, user)
        st = (
            await service.a.feishu.status()
            if service.a.feishu is not None
            else {"app_configured": False, "webhook_configured": False}
        )
        feishu_id = ""
        for rec in await service.store.list_repos():
            if not rec.active:
                continue
            for p in await service.store.list_member_dispatch(rec.repo):
                if p.login.lower() == user.login.lower():
                    val = (p.feishu_open_id or "").strip()
                    if val.lower().startswith("ou_"):
                        feishu_id = val
                        break
                    if val and not feishu_id:
                        feishu_id = val
            if feishu_id.lower().startswith("ou_"):
                break
        prefs = parse_feishu_user_prefs(
            await service.store.get_state(feishu_user_prefs_key(user.login))
        )
        return {
            "login": user.login,
            "feishu_open_id": feishu_id,
            "app_configured": bool(st.get("app_configured")),
            "webhook_configured": bool(st.get("webhook_configured")),
            "prefs": prefs.model_dump(mode="json"),
        }

    @r.put("/settings/feishu/me")
    async def update_my_feishu_settings(
        request: Request,
        body: MyFeishuSettingsBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Update the signed-in user's own Feishu identity and personal Feishu preferences."""
        service = service_of(request)
        await require_feishu_access(service, user)
        now = service.a.clock.now()
        feishu_id = ""
        if body.feishu_open_id is not None:
            feishu_id = body.feishu_open_id.strip()
            active_repos = [
                rec.repo for rec in await service.store.list_repos() if rec.active
            ]
            manager = await is_service_manager(service, user.login)
            existing_oids: set[str] = set()
            for repo in active_repos:
                for p in await service.store.list_member_dispatch(repo):
                    if p.login.lower() == user.login.lower() and p.feishu_open_id:
                        existing_oids.add(p.feishu_open_id.strip())
            if not manager and is_protected_feishu_open_id_change(
                feishu_id, existing_oids
            ):
                raise HTTPException(
                    403,
                    "only the service owner, a service admin, or the Feishu bot verification flow may bind a Feishu open_id (ou_...)",
                )
            for repo in active_repos:
                existing = {
                    p.login.lower(): p
                    for p in await service.store.list_member_dispatch(repo)
                }
                cur = existing.get(user.login.lower())
                updated = (
                    cur.model_copy(
                        update={
                            "feishu_open_id": feishu_id,
                            "updated_by": user.login,
                            "updated_at": now,
                        }
                    )
                    if cur is not None
                    else MemberDispatchProfile(
                        repo=repo,
                        login=user.login,
                        feishu_open_id=feishu_id,
                        updated_by=user.login,
                        updated_at=now,
                    )
                )
                await service.store.save_member_dispatch(updated)
            if manager:
                invalidate_feishu_group_cache(service.store)
        else:
            for rec in await service.store.list_repos():
                if not rec.active:
                    continue
                for p in await service.store.list_member_dispatch(rec.repo):
                    if p.login.lower() == user.login.lower() and p.feishu_open_id:
                        feishu_id = p.feishu_open_id.strip()
                        break
                if feishu_id:
                    break

        if body.prefs is not None:
            prefs = body.prefs
            await service.store.set_state(
                feishu_user_prefs_key(user.login), prefs.model_dump(mode="json")
            )
        else:
            prefs = parse_feishu_user_prefs(
                await service.store.get_state(feishu_user_prefs_key(user.login))
            )

        await service.store.add_audit(
            AuditEntry(
                kind="feishu_prefs",
                actor=user.login,
                summary=f"updated personal Feishu settings for @{user.login}",
                data={
                    "feishu_bound": bool(feishu_id),
                    "enabled": prefs.enabled,
                    "reply_mode": prefs.reply_mode,
                },
            )
        )
        return {
            "login": user.login,
            "feishu_open_id": feishu_id,
            "prefs": prefs.model_dump(mode="json"),
        }

    @r.post("/settings/feishu/me/test")
    async def test_my_feishu_dm(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Send a test Feishu DM card to the signed-in user's own bound Feishu ID."""
        service = service_of(request)
        await require_feishu_access(service, user)
        if service.a.feishu is None:
            raise HTTPException(409, "Feishu adapter is not enabled on this host")
        st = await service.a.feishu.status()
        if not st.get("app_configured"):
            raise HTTPException(
                409, "Feishu app credentials (FEISHU_APP_ID/SECRET) are not configured"
            )
        target = ""
        for rec in await service.store.list_repos():
            if not rec.active:
                continue
            for p in await service.store.list_member_dispatch(rec.repo):
                if p.login.lower() == user.login.lower():
                    val = (p.feishu_open_id or "").strip()
                    if val.lower().startswith("ou_"):
                        target = val
                        break
                    if val and not target:
                        target = val
            if target.lower().startswith("ou_"):
                break
        if not target:
            raise HTTPException(400, "Set and save your Feishu email or open_id first.")
        prefs = parse_feishu_user_prefs(
            await service.store.get_state(feishu_user_prefs_key(user.login))
        )
        card = build_feishu_test_dm_card(
            user.login,
            dashboard_url=(service.settings.base_url or "").rstrip("/"),
            zh=pref_is_zh(prefs),
        )
        try:
            sent = await service.a.feishu.send_user_card(target, card)
            return {"ok": bool(sent), "target": target}
        except Exception as exc:
            msg, _ = redact_secrets(str(exc))
            return {"ok": False, "target": target, "error": msg}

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
                msg, _ = redact_secrets(str(exc))
                result["card_sent"] = False
                result["card_error"] = msg
        return result

    # -- Repository mainlines, Feishu sources, draft, reconciliation -------------

    @r.get("/repos/{repo:path}/mainlines")
    async def get_mainlines(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_feishu_access(service, user, repo)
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
            if has_failing_ci(pr, profile):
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
        emergent_tasks = await _collect_emergent_tasks(
            service, repo, roadmap, open_prs, cls_map
        )
        signal_coverage: dict[str, list[str]] = {
            "plan": [],
            "scrum": [],
            "assignment": [],
        }
        if roadmap is not None:
            for src in roadmap.sources:
                if not src.enabled:
                    continue
                for sig in src.effective_signals():
                    signal_coverage[sig].append(src.title)
        feedback_settings = await load_feedback_settings(service, repo)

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
            "emergent_tasks": emergent_tasks,
            "signal_coverage": signal_coverage,
            "feedback_settings": feedback_settings,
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
        await require_feishu_access(service, user, repo)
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

    @r.post("/repos/{repo:path}/mainlines/sources/probe")
    async def probe_feishu_source(
        request: Request,
        repo: str,
        body: SourceProbeBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        ref = parse_feishu_url(body.url)
        if ref is None:
            return {
                "ok": False,
                "kind": None,
                "hint_code": "invalid_url",
                "error": "URL must be a Feishu/Lark Docx (/docx/...), Wiki (/wiki/...), Bitable (/base/...), or Sheet (/sheets/...) link",
            }
        if service.a.feishu is None:
            return {
                "ok": False,
                "kind": ref.kind,
                "hint_code": "auth",
                "error": "Feishu adapter is not enabled on this host",
            }
        st = await service.a.feishu.status()
        if not st.get("app_configured"):
            return {
                "ok": False,
                "kind": ref.kind,
                "hint_code": "auth",
                "error": "FEISHU_APP_ID and FEISHU_APP_SECRET are not configured yet",
            }
        try:
            doc = await service.a.feishu.fetch_doc(ref)
        except Exception as exc:
            msg, _ = redact_secrets(str(exc))
            return {
                "ok": False,
                "kind": ref.kind,
                "hint_code": classify_feishu_error(msg),
                "error": msg,
            }
        return {
            "ok": True,
            "kind": doc.kind,
            "title": doc.title,
            "chars": len(doc.markdown),
            "records_count": len(doc.records),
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
        await require_feishu_access(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        ref = parse_feishu_url(body.url)
        if ref is None:
            raise HTTPException(
                422,
                "URL must be a Feishu/Lark Docx (/docx/...), Wiki (/wiki/...), Bitable (/base/...), or Sheet (/sheets/...) link",
            )
        current = await service.knowledge.mainlines(repo) or MainlineRoadmap()
        sid = slugify(body.title, fallback=f"feishu_{ref.token[:8]}")
        signals = (
            list(body.signals)
            if body.signals
            else infer_feishu_signals(body.title, body.role)
        )
        new_src = FeishuSourceConfig(
            id=sid,
            title=body.title.strip(),
            url=ref.url,
            kind=ref.kind,
            role=body.role,
            signals=signals,
            write_back=body.write_back,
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
        await require_feishu_access(service, user, repo)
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

    @r.patch("/repos/{repo:path}/mainlines/sources/{source_id}")
    async def update_feishu_source(
        request: Request,
        repo: str,
        source_id: str,
        body: SourceUpdateBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        current = await service.knowledge.mainlines(repo)
        if current is None:
            raise HTTPException(404, "no roadmap configured")
        found = False
        next_sources: list[FeishuSourceConfig] = []
        for s in current.sources:
            if s.id == source_id:
                found = True
                upd: dict[str, Any] = {}
                if body.signals is not None:
                    upd["signals"] = list(body.signals)
                if body.write_back is not None:
                    upd["write_back"] = body.write_back
                if body.enabled is not None:
                    upd["enabled"] = body.enabled
                next_sources.append(s.model_copy(update=upd))
            else:
                next_sources.append(s)
        if not found:
            raise HTTPException(404, f"source {source_id!r} not found")
        updated = current.model_copy(
            update={
                "sources": next_sources,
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
            f"Update Feishu source {source_id} settings for {repo}",
        )
        return {"applied": applied, "reason": reason, "change": change}

    @r.put("/repos/{repo:path}/mainlines/feedback-settings")
    async def save_feedback_settings_route(
        request: Request,
        repo: str,
        body: FeedbackSettingsBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_grant(
            service, user, repo, Grant.PR_ASSIGN, "configure Feishu feedback"
        )
        await require_feishu_access(service, user, repo)
        raw = await service.store.get_state(FEEDBACK_CFG_STATE.format(repo=repo))
        next_cfg = dict(raw) if isinstance(raw, dict) else {}
        next_cfg["auto_writeback"] = body.auto_writeback
        next_cfg["notify_users_on_assign"] = body.notify_users_on_assign
        await service.store.set_state(FEEDBACK_CFG_STATE.format(repo=repo), next_cfg)
        return await load_feedback_settings(service, repo)

    @r.post("/repos/{repo:path}/mainlines/feishu-feedback")
    async def push_feishu_feedback_route(
        request: Request,
        repo: str,
        body: FeishuFeedbackBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_grant(
            service, user, repo, Grant.PR_ASSIGN, "push progress feedback to Feishu"
        )
        await require_feishu_access(service, user, repo)
        res = await execute_feishu_feedback(
            service,
            repo,
            write_docs=body.write_docs,
            notify_users=body.notify_users,
            notify_group=body.notify_group,
            source_ids=body.source_ids,
            target_logins=body.logins,
        )
        await service.store.add_audit(
            AuditEntry(
                kind="feishu.feedback",
                repo=repo,
                actor=user.login,
                summary=f"pushed Feishu feedback for {repo}",
                data={
                    "docs": len(res["docs_updated"]),
                    "users": len(res["users_notified"]),
                    "group": res["group_sent"],
                },
            )
        )
        return res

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
        await require_feishu_access(service, user, repo)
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
        await require_feishu_access(service, user, repo)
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
        await require_feishu_access(service, user, repo)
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
            if isinstance(draft.get("doc_digest"), str) and draft["doc_digest"]:
                await service.store.set_state(
                    LAST_DOC_DIGEST_STATE.format(repo=repo), draft["doc_digest"]
                )
            if isinstance(draft.get("plan_digest"), str) and draft["plan_digest"]:
                await service.store.set_state(
                    LAST_PLAN_DIGEST_STATE.format(repo=repo), draft["plan_digest"]
                )
            await service.store.set_state(
                LAST_SYNC_STATE.format(repo=repo), service.a.clock.now().isoformat()
            )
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
        await require_feishu_access(service, user, repo)
        draft = await load_mainline_draft(service.store, repo)
        if isinstance(draft, dict):
            if isinstance(draft.get("doc_digest"), str) and draft["doc_digest"]:
                await service.store.set_state(
                    LAST_DOC_DIGEST_STATE.format(repo=repo), draft["doc_digest"]
                )
            if isinstance(draft.get("plan_digest"), str) and draft["plan_digest"]:
                await service.store.set_state(
                    LAST_PLAN_DIGEST_STATE.format(repo=repo), draft["plan_digest"]
                )
            await service.store.set_state(
                LAST_SYNC_STATE.format(repo=repo), service.a.clock.now().isoformat()
            )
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
        await require_feishu_access(service, user, repo)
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
        await require_feishu_access(service, user, repo)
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
