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

"""Daily Scrum board, PR standup tracking, mainline timeline/progress updates,
and bidirectional Feishu Scrum Docx/Wiki section sync endpoints."""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..domain.access import Grant
from ..domain.agents import AgentTask, TaskKind
from ..domain.ids import new_id
from ..domain.mainlines import (
    FeishuSourceConfig,
    MainlineMilestone,
    MainlineProgressUpdate,
    MainlineRoadmap,
    MainlineStatus,
    parse_feishu_url,
)
from ..domain.merge_schedule import ScheduleState
from ..domain.merge_schedule import state_key as schedule_state_key
from ..domain.records import AuditEntry
from ..domain.review import ReviewState, classify_review_state
from ..domain.run_ci import ci_view
from ..domain.scrum import (
    MAX_SCRUM_DAY_ENTRIES,
    MAX_SCRUM_TRACKED_PRS,
    EmbeddedBitableRef,
    ReleaseInfo,
    ScrumBoardState,
    ScrumDay,
    ScrumEntry,
    ScrumTrackedPr,
    format_feishu_date_heading,
    normalize_date_iso,
    parse_embedded_bitable_for_repo,
    parse_feishu_scrum_markdown,
    render_feishu_scrum_day_lines,
    render_feishu_scrum_pr_lines,
    render_feishu_scrum_release_lines,
    scrum_board_key,
)
from ..domain.secrets import redact_secrets
from ..domain.snapshot import Mergeable, PrSnapshot, PrState, ReviewEventState
from ..playbooks.dispatch_plan import load_digest_config
from ..playbooks.mainline_sync import (
    DOC_CACHE_STATE,
    load_alignments,
    load_cached_doc,
)
from ..playbooks.prompts import schema_hint, untrusted
from ..service import Service
from .api import _repo, access_of, require_propose, require_view, service_of
from .auth import User, current_user
from .feishu_access import require_feishu_access
from .mainlines import _commit_roadmap, pr_mainline_row

log = logging.getLogger(__name__)


class ScrumDaySaveBody(BaseModel):
    summary: str = Field(default="", max_length=600)
    entries: list[ScrumEntry] = Field(
        default_factory=list, max_length=MAX_SCRUM_DAY_ENTRIES
    )


class ScrumReleaseSaveBody(BaseModel):
    release: ReleaseInfo


class ScrumTrackedPrsSaveBody(BaseModel):
    tracked_prs: list[ScrumTrackedPr] = Field(
        default_factory=list, max_length=MAX_SCRUM_TRACKED_PRS
    )


class ScrumAlignStatusBody(BaseModel):
    numbers: list[int] | None = None
    remove_closed: bool = False


class ScrumSettingsBody(BaseModel):
    auto_sync_feishu: bool | None = None
    scrum_source_id: str | None = None


class ScrumDigestItem(BaseModel):
    mainline: str = ""
    topic: str = ""
    owner: str = ""
    summary: str
    pr_numbers: list[int] = Field(default_factory=list)


class ScrumAiDigest(BaseModel):
    headline: str = ""
    highlights: list[ScrumDigestItem] = Field(default_factory=list)
    blockers: list[ScrumDigestItem] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)


class ScrumAiDigestBody(BaseModel):
    force: bool = False


class ScrumFeishuPullBody(BaseModel):
    source_id: str | None = None
    overwrite_date: str | None = None


class ScrumFeishuPushBody(BaseModel):
    source_id: str | None = None
    date: str | None = None
    include_release: bool = True
    include_pr: bool = True
    include_day: bool = True
    force: bool = False


class DeliverableQuickPatch(BaseModel):
    id: str
    doc_status: str | None = None
    owner: str | None = None
    due_date: str | None = None
    critical_path: bool | None = None


class MainlineProgressUpdateBody(BaseModel):
    summary: str = Field(default="", max_length=1000)
    date: str | None = None
    status: MainlineStatus | None = None
    progress_override: int | None = Field(default=None, ge=0, le=100)
    clear_progress_override: bool = False
    start_date: str | None = None
    target_date: str | None = None
    milestones: list[MainlineMilestone] | None = None
    deliverable_updates: list[DeliverableQuickPatch] = Field(default_factory=list)
    pr_numbers: list[int] = Field(default_factory=list)


def _recover_scrum_board(raw: dict[str, Any], repo: str) -> ScrumBoardState:
    """Salvage valid fields from a persisted board dict when strict validation fails
    so a single malformed/oversized field never silently wipes tracked PRs or days."""
    board = ScrumBoardState(repo=repo)
    rel_raw = raw.get("release")
    if isinstance(rel_raw, dict):
        try:
            board.release = ReleaseInfo.model_validate(rel_raw)
        except Exception:
            pass
    bt_raw = raw.get("embedded_bitable")
    if isinstance(bt_raw, dict):
        try:
            board.embedded_bitable = EmbeddedBitableRef.model_validate(bt_raw)
        except Exception:
            pass
    prs_raw = raw.get("tracked_prs")
    if isinstance(prs_raw, list):
        recovered_prs: list[ScrumTrackedPr] = []
        for item in prs_raw[:MAX_SCRUM_TRACKED_PRS]:
            if not isinstance(item, dict):
                continue
            try:
                recovered_prs.append(ScrumTrackedPr.model_validate(item))
            except Exception:
                continue
        board.tracked_prs = recovered_prs
    days_raw = raw.get("days")
    if isinstance(days_raw, dict):
        recovered_days: dict[str, ScrumDay] = {}
        for d_key, d_val in days_raw.items():
            if not isinstance(d_key, str) or not isinstance(d_val, dict):
                continue
            try:
                recovered_days[d_key] = ScrumDay.model_validate(d_val)
            except Exception:
                entries_raw = d_val.get("entries")
                entries_ok: list[ScrumEntry] = []
                if isinstance(entries_raw, list):
                    for e in entries_raw[:MAX_SCRUM_DAY_ENTRIES]:
                        if not isinstance(e, dict):
                            continue
                        try:
                            entries_ok.append(ScrumEntry.model_validate(e))
                        except Exception:
                            continue
                try:
                    recovered_days[d_key] = ScrumDay.model_validate(
                        {
                            **d_val,
                            "date": d_val.get("date") or d_key,
                            "entries": entries_ok,
                        }
                    )
                except Exception:
                    continue
        board.days = recovered_days
    if isinstance(raw.get("auto_sync_feishu"), bool):
        board.auto_sync_feishu = raw["auto_sync_feishu"]
    for attr in ("scrum_source_id", "last_imported_revision", "last_synced_revision"):
        val = raw.get(attr)
        if isinstance(val, str) and val:
            setattr(board, attr, val)
    synced_raw = raw.get("last_synced_at")
    if isinstance(synced_raw, str) and synced_raw:
        try:
            board.last_synced_at = datetime.fromisoformat(synced_raw)
        except Exception:
            pass
    return board


async def load_scrum_board(service: Service, repo: str) -> ScrumBoardState:
    raw = await service.store.get_state(scrum_board_key(repo))
    if isinstance(raw, dict):
        try:
            return ScrumBoardState.model_validate({**raw, "repo": repo})
        except Exception as exc:
            log.warning(
                "scrum board validation failed for %s (%s); recovering valid fields",
                repo,
                exc,
            )
            return _recover_scrum_board(raw, repo)
    return ScrumBoardState(repo=repo)


async def save_scrum_board(service: Service, board: ScrumBoardState) -> None:
    # Retain up to 45 most recent days to keep state compact
    if len(board.days) > 45:
        keep = set(sorted(board.days.keys(), reverse=True)[:45])
        board.days = {k: v for k, v in board.days.items() if k in keep}
    await service.store.set_state(
        scrum_board_key(board.repo), board.model_dump(mode="json")
    )


def _pick_scrum_source(
    roadmap: MainlineRoadmap | None, preferred_id: str | None = None
) -> FeishuSourceConfig | None:
    if roadmap is None:
        return None
    enabled = [s for s in roadmap.sources if s.enabled and s.kind in ("docx", "wiki")]
    if not enabled:
        return None
    if preferred_id:
        for s in enabled:
            if s.id == preferred_id:
                return s
    for s in enabled:
        if "scrum" in s.effective_signals() or s.role in ("scrum", "weekly"):
            return s
    return enabled[0]


async def _member_maps(
    service: Service, repo: str
) -> tuple[dict[str, str], dict[str, str], set[str], list[dict[str, str]]]:
    """Return ``(open_id_to_login, login_to_open_id, known_logins, members_list)``."""
    open_to_login: dict[str, str] = {}
    login_to_open: dict[str, str] = {}
    known: set[str] = set()
    members_by_low: dict[str, dict[str, str]] = {}

    for prof in await service.store.list_member_dispatch(repo):
        lg = prof.login.strip()
        if not lg:
            continue
        known.add(lg)
        oid = (prof.feishu_open_id or "").strip()
        if oid.lower().startswith("ou_"):
            open_to_login[oid] = lg
            open_to_login[oid.lower()] = lg
            login_to_open[lg.lower()] = oid
        members_by_low[lg.lower()] = {
            "login": lg,
            "name": "",
            "feishu_open_id": oid,
        }

    for alias in await service.store.list_aliases():
        lg = alias.login.strip()
        if not lg:
            continue
        known.add(lg)
        row = members_by_low.setdefault(
            lg.lower(), {"login": lg, "name": "", "feishu_open_id": ""}
        )
        if not row["name"] and alias.alias.strip():
            row["name"] = alias.alias.strip()

    members = sorted(members_by_low.values(), key=lambda m: m["login"].lower())
    return open_to_login, login_to_open, known, members


async def _sync_embedded_bitable(
    service: Service,
    repo: str,
    board: ScrumBoardState,
    src: FeishuSourceConfig,
) -> tuple[EmbeddedBitableRef | None, int]:
    """Fetch embedded ``reference_base`` Bitables from ``src`` and align ``board.tracked_prs``."""
    if service.a.feishu is None:
        return board.embedded_bitable, 0
    ref = parse_feishu_url(src.url)
    if ref is None:
        return board.embedded_bitable, 0
    try:
        tables = await service.a.feishu.fetch_scrum_embedded_tables(ref)
    except Exception:
        return board.embedded_bitable, 0
    bt_ref, bt_rows = parse_embedded_bitable_for_repo(tables, repo=repo)
    if bt_ref is None:
        return board.embedded_bitable, 0
    board.embedded_bitable = bt_ref
    dirty_by_num = {tp.number: tp for tp in board.tracked_prs if tp.dirty}
    merged: list[ScrumTrackedPr] = []
    seen: set[int] = set()
    for row in bt_rows:
        seen.add(row.number)
        if row.number in dirty_by_num:
            d = dirty_by_num[row.number]
            merged.append(
                d.model_copy(update={"record_id": row.record_id or d.record_id})
            )
        else:
            merged.append(row)
    for num, d in dirty_by_num.items():
        if num not in seen:
            merged.append(d)
    board.tracked_prs = merged
    return bt_ref, len(bt_rows)


async def _bootstrap_from_cache(
    service: Service,
    repo: str,
    board: ScrumBoardState,
    roadmap: MainlineRoadmap | None,
) -> ScrumBoardState:
    """When a repository has no Scrum days (or hasn't synced its embedded PR table yet),
    bootstrap from its cached Feishu Scrum doc and embedded Bitable."""
    src = _pick_scrum_source(roadmap, board.scrum_source_id)
    if src is None:
        return board
    changed = False
    if not board.days and not board.last_imported_revision:
        cached = await load_cached_doc(service.store, repo, src.id)
        if cached is not None and cached.markdown:
            open_to_login, _, known, _ = await _member_maps(service, repo)
            aliases = await service.store.list_aliases()
            rel, parsed_days, pr_nums = parse_feishu_scrum_markdown(
                cached.markdown,
                repo=repo,
                roadmap=roadmap,
                aliases=aliases,
                known_logins=known,
                open_id_to_login=open_to_login,
            )
            if not board.release.theme and rel.theme:
                board.release.theme = rel.theme
            if not board.release.release_manager and rel.release_manager:
                board.release.release_manager = rel.release_manager
            if not board.release.code_freeze_date and rel.code_freeze_date:
                board.release.code_freeze_date = rel.code_freeze_date
            if not board.release.release_date and rel.release_date:
                board.release.release_date = rel.release_date
            if not board.release.milestones and rel.milestones:
                board.release.milestones = rel.milestones
            board.days.update(parsed_days)
            existing_nums = {tp.number for tp in board.tracked_prs}
            for n in pr_nums:
                if n not in existing_nums:
                    board.tracked_prs.append(ScrumTrackedPr(number=n, pinned=True))
                    existing_nums.add(n)
            board.scrum_source_id = src.id
            if cached.revision:
                board.last_imported_revision = cached.revision
                if not board.last_synced_revision:
                    board.last_synced_revision = cached.revision
            changed = True
    if board.embedded_bitable is None and service.a.feishu is not None:
        st = await service.a.feishu.status()
        if st.get("app_configured"):
            bt_ref, _ = await _sync_embedded_bitable(service, repo, board, src)
            if bt_ref is not None:
                board.scrum_source_id = src.id
                changed = True
    if changed:
        await save_scrum_board(service, board)
    return board


_INTERNAL_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_MERGE_TODAY_TOKENS = ("merge today", "今日 merge", "今日合入", "ready to merge")
_PENDING_DOC_TOKENS = ("pending", "排队", "未 ready", "待 review", "待评审")
_PENDING_SELECT_TOKENS = ("pending", "排队", "待 review", "待评审")
_UNDER_REVIEW_TOKENS = (
    "under review",
    "正在 review",
    "正在评审",
    "reviewing",
    "审阅中",
)
_NOT_READY_TOKENS = ("未 ready", "not ready", "draft", "学生")
_MANUAL_HOLD_TOKENS = ("reject", "拒绝", "内部", "hold", "暂缓")


def _match_status_option(options: list[str], tokens: tuple[str, ...]) -> str:
    for tok in tokens:
        for opt in options:
            if tok in opt.strip().lower():
                return opt
    return ""


def _suggest_doc_status(
    pr: PrSnapshot | None,
    *,
    doc_status: str,
    status_options: list[str],
    rstate: ReviewState,
    ci_state: str,
    merge_phase: str,
    armed: bool,
    has_conflict: bool,
) -> tuple[str, str, str]:
    """Map live Auto-Maintainer / GitHub system state onto the Scrum table's status options.

    Returns ``(suggested_doc_status, suggested_action, suggested_reason)`` where
    ``suggested_action`` is ``""`` (already aligned), ``"update_status"``, or ``"remove"``.
    """
    if pr is None:
        return "", "", ""
    if pr.state == PrState.MERGED:
        return "", "remove", "GitHub 已合入"
    if pr.state == PrState.CLOSED:
        return "", "remove", "GitHub 已关闭"

    opts = [o for o in status_options if o.strip()]
    if not opts:
        opts = ["Pending Review", "Under Review", "Merge Today"]

    ds_clean = (doc_status or "").strip()
    ds_low = ds_clean.lower()
    # Respect intentional manual hold/internal tags unless the PR is actively armed for merge
    if ds_low and any(tok in ds_low for tok in _MANUAL_HOLD_TOKENS) and not armed:
        return "", "", ""

    opt_not_ready = _match_status_option(opts, _NOT_READY_TOKENS)
    opt_pending = _match_status_option(opts, _PENDING_SELECT_TOKENS) or opt_not_ready
    opt_under = _match_status_option(opts, _UNDER_REVIEW_TOKENS)
    opt_merge = _match_status_option(opts, _MERGE_TODAY_TOKENS)

    approved = pr.review_decision == "APPROVED" or (
        rstate == ReviewState.UP_TO_DATE
        and any(r.state == ReviewEventState.APPROVED for r in pr.reviews)
    )
    ci_failed = ci_state == "failed" or merge_phase == "failed"
    has_review_activity = (
        len(pr.reviews) > 0
        or rstate
        in (
            ReviewState.FOLLOWUP_REVIEW,
            ReviewState.APPROVED_NEW_COMMITS,
            ReviewState.UP_TO_DATE,
        )
        or pr.review_decision in ("APPROVED", "CHANGES_REQUESTED")
    )

    target = ""
    reason = ""
    if armed or (approved and not ci_failed and not has_conflict and not pr.is_draft):
        target = opt_merge or opt_under
        reason = "已进入合并队列" if armed else "已批准且满足合入条件"
    elif pr.is_draft:
        target = opt_not_ready or opt_pending
        reason = "PR 仍为 Draft"
    elif has_review_activity:
        target = opt_under
        if approved and (ci_failed or has_conflict):
            reason = "已批准但存在 CI/冲突阻塞"
        elif pr.review_decision == "CHANGES_REQUESTED":
            reason = "评审要求修改中"
        elif pr.reviews:
            reason = f"已有 {len(pr.reviews)} 条评审记录"
        else:
            reason = "已进入评审流程"
    else:
        target = opt_pending
        reason = "尚无评审，等待认领"

    if target and target != ds_clean:
        return target, "update_status", reason
    return "", "", ""


def _size_bucket(additions: int, deletions: int) -> str:
    total = max(0, additions) + max(0, deletions)
    if total < 50:
        return "XS"
    if total < 250:
        return "S"
    if total < 800:
        return "M"
    if total < 2500:
        return "L"
    return "XL"


def _is_internal_pr(
    pr: PrSnapshot | None,
    internal_logins: set[str],
    doc_status: str,
) -> bool:
    if "内部" in (doc_status or ""):
        return True
    if pr is None:
        return False
    if pr.author_association.upper() in _INTERNAL_ASSOCIATIONS:
        return True
    return bool(pr.author and pr.author.lower() in internal_logins)


def _compute_pr_alerts(
    pr: PrSnapshot | None,
    *,
    doc_status: str,
    rstate: ReviewState,
    ci_state: str,
    merge_phase: str,
    armed: bool,
    has_conflict: bool,
    idle_hours: float,
) -> tuple[list[dict[str, str]], bool, bool]:
    """Compare live GitHub status against Feishu Scrum table status to flag drift & blockers."""
    alerts: list[dict[str, str]] = []
    has_drift = False
    needs_attention = False
    if pr is None:
        return alerts, has_drift, needs_attention

    ds = (doc_status or "").strip().lower()
    if pr.state == PrState.MERGED:
        alerts.append(
            {"code": "merged_in_table", "label": "GitHub 已合入", "tone": "ok"}
        )
        return alerts, True, False
    if pr.state == PrState.CLOSED:
        alerts.append(
            {"code": "closed_in_table", "label": "GitHub 已关闭", "tone": "muted"}
        )
        return alerts, True, False

    approved = pr.review_decision == "APPROVED" or (
        rstate == ReviewState.UP_TO_DATE
        and any(r.state == ReviewEventState.APPROVED for r in pr.reviews)
    )
    wants_merge_today = any(tok in ds for tok in _MERGE_TODAY_TOKENS)
    doc_is_pending = any(tok in ds for tok in _PENDING_DOC_TOKENS)
    ci_failed = ci_state == "failed" or merge_phase == "failed"

    if wants_merge_today and (ci_failed or has_conflict or pr.is_draft or not approved):
        reason = (
            "CI 失败"
            if ci_failed
            else "有冲突"
            if has_conflict
            else "仍为 Draft"
            if pr.is_draft
            else "尚未批准"
        )
        alerts.append(
            {
                "code": "merge_blocked",
                "label": f"今日合入受阻·{reason}",
                "tone": "bad",
            }
        )
        has_drift = True
        needs_attention = True
    else:
        if ci_failed:
            alerts.append({"code": "ci_failed", "label": "CI 失败", "tone": "bad"})
            needs_attention = True
        if has_conflict:
            alerts.append({"code": "conflicting", "label": "有冲突", "tone": "bad"})
            needs_attention = True

    if doc_is_pending and (approved or armed):
        alerts.append(
            {
                "code": "ready_to_advance",
                "label": "已入队可推进" if armed else "已批准可推进",
                "tone": "accent",
            }
        )
        has_drift = True

    if idle_hours >= 72.0 and not armed:
        days = int(idle_hours // 24)
        alerts.append({"code": "stale", "label": f"{days}d 未更新", "tone": "warn"})
        needs_attention = True

    return alerts, has_drift, needs_attention


async def _build_focus_prs(
    service: Service,
    repo: str,
    board: ScrumBoardState,
    roadmap: MainlineRoadmap | None,
    *,
    include_scores: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Build enriched focus PR rows for the Scrum ``# PR`` planning table,
    open PR picker, and unlisted high-priority PR suggestions."""
    now = service.a.clock.now()
    profile = await service.profiles.active(repo)
    open_prs = await service.store.list_snapshots(repo, open_only=True)
    all_prs = await service.store.list_snapshots(repo, open_only=False)
    open_by_num = {p.number: p for p in open_prs}
    all_by_num = {p.number: p for p in all_prs}
    all_by_num.update(open_by_num)

    alignments = await load_alignments(service.store, repo)
    cls_map = {c.number: c for c in await service.store.list_pr_classifications(repo)}
    evaluations = (
        {ev.number: ev for ev in await service.store.list_evaluations(repo)}
        if include_scores
        else {}
    )
    assignees = await service.store.list_assignees(repo)
    by_pr: dict[int, list[dict[str, str]]] = {}
    for a in assignees:
        by_pr.setdefault(a.number, []).append({"login": a.login, "role": a.role})
    arms = {a.number: a for a in await service.store.list_arms(repo)}
    ids = service.info.identities | (
        set(profile.people.review_identities) if profile else set()
    )
    own = await service.posted_as_people(repo)
    gate_label = profile.label_for("ci_gate") if profile else None

    internal_logins: set[str] = set()
    try:
        internal_logins |= {
            m.lower() for m in await service.governance.members_of(repo)
        }
    except Exception:
        pass
    try:
        for dp in await service.store.list_member_dispatch(repo):
            if dp.login:
                internal_logins.add(dp.login.lower())
    except Exception:
        pass
    if profile is not None:
        internal_logins |= {m.lower() for m in profile.people.review_identities}

    tracked_map = {tp.number: tp for tp in board.tracked_prs}
    # Strictly align with the Scrum PR table (embedded Bitable or explicit tracked PRs)
    # so the page mirrors the Scrum document 1:1 without dumping dozens of unrelated PRs.
    candidate_nums: list[int] = []
    seen: set[int] = set()
    if board.tracked_prs or board.embedded_bitable is not None:
        for tp in board.tracked_prs:
            if tp.number not in seen:
                seen.add(tp.number)
                candidate_nums.append(tp.number)
    else:
        for pr in open_prs:
            if pr.number in seen:
                continue
            cls = cls_map.get(pr.number)
            ml_row = pr_mainline_row(
                pr.number,
                roadmap,
                alignments,
                category_id=cls.effective_category if cls else None,
                topic_id=cls.effective_topic if cls else None,
            )
            if pr.number in arms or (
                ml_row is not None and ml_row["alignment"] == "critical_path"
            ):
                seen.add(pr.number)
                candidate_nums.append(pr.number)

    rows: list[dict[str, Any]] = []
    for num in candidate_nums:
        pr: PrSnapshot | None = all_by_num.get(num)
        tp = tracked_map.get(num)
        if pr is None and tp is None:
            continue
        if pr is not None and pr.state != PrState.OPEN and tp is None:
            continue
        cls = cls_map.get(num)
        ev = evaluations.get(num)
        ml_row = pr_mainline_row(
            num,
            roadmap,
            alignments,
            category_id=cls.effective_category if cls else None,
            topic_id=cls.effective_topic if cls else None,
        )
        rstate = (
            classify_review_state(
                pr,
                ids,
                profile.comments.legacy_markers,
                profile.scope.include_drafts,
                own_actions=own,
            ).state
            if (pr is not None and profile and pr.state == PrState.OPEN)
            else ReviewState.NEW_REVIEW
        )
        cview = (
            ci_view(pr, gate_label, profile.ci.start)
            if (pr is not None and profile and pr.state == PrState.OPEN)
            else None
        )
        arm = arms.get(num)
        merge_phase = ""
        if arm is not None:
            raw_s = await service.store.get_state(schedule_state_key(repo, num))
            if isinstance(raw_s, dict):
                try:
                    merge_phase = ScheduleState.model_validate(raw_s).phase
                except Exception:
                    merge_phase = "queued"
            else:
                merge_phase = "queued"

        age_hours = (
            max(0.0, round((now - pr.created_at).total_seconds() / 3600.0, 1))
            if (pr is not None and pr.created_at is not None)
            else 0.0
        )
        ref_time = (pr.updated_at or pr.created_at) if pr is not None else None
        idle_hours = (
            max(0.0, round((now - ref_time).total_seconds() / 3600.0, 1))
            if ref_time is not None
            else 0.0
        )
        has_conflict = bool(pr is not None and pr.mergeable == Mergeable.CONFLICTING)
        doc_status = tp.doc_status if tp else ""
        ci_state = cview.state if cview else ""
        status_label = (
            _pr_status_label(pr, rstate, ci_state, merge_phase)
            if pr is not None
            else "未知"
        )
        alerts, has_drift, needs_attention = _compute_pr_alerts(
            pr,
            doc_status=doc_status,
            rstate=rstate,
            ci_state=ci_state,
            merge_phase=merge_phase,
            armed=arm is not None,
            has_conflict=has_conflict,
            idle_hours=idle_hours,
        )
        bt_options = (
            list(board.embedded_bitable.status_options)
            if board.embedded_bitable is not None
            else []
        )
        sug_status, sug_action, sug_reason = _suggest_doc_status(
            pr,
            doc_status=doc_status,
            status_options=bt_options,
            rstate=rstate,
            ci_state=ci_state,
            merge_phase=merge_phase,
            armed=arm is not None,
            has_conflict=has_conflict,
        )
        if sug_action:
            has_drift = True
        additions = pr.additions if pr is not None else 0
        deletions = pr.deletions if pr is not None else 0
        files_count = len(pr.files) if pr is not None else 0
        is_internal = _is_internal_pr(pr, internal_logins, doc_status)
        rows.append(
            {
                "number": num,
                "record_id": tp.record_id if tp else None,
                "title": pr.title
                if pr is not None
                else (
                    tp.summary.splitlines()[0] if tp and tp.summary else f"PR #{num}"
                ),
                "summary": (
                    tp.summary
                    if tp and tp.summary
                    else (pr.title if pr is not None else "")
                ),
                "ai_summary": (ev.summary or "").strip() if ev is not None else "",
                "tier": ev.tier if ev is not None else None,
                "priority_score": round(float(ev.total), 1) if ev is not None else None,
                "matched_goals": list(ev.matched_goals) if ev is not None else [],
                "is_internal": is_internal,
                "author_association": pr.author_association if pr is not None else "",
                "additions": additions,
                "deletions": deletions,
                "files_count": files_count,
                "size_bucket": _size_bucket(additions, deletions)
                if (additions or deletions)
                else "",
                "has_conflict": has_conflict,
                "url": pr.url
                if pr is not None
                else f"https://github.com/{repo}/pull/{num}",
                "author": pr.author if pr is not None else "",
                "state": str(pr.state).lower() if pr is not None else "open",
                "is_draft": pr.is_draft if pr is not None else False,
                "age_hours": age_hours,
                "idle_hours": idle_hours,
                "review_state": str(rstate),
                "ci_state": ci_state,
                "armed": arm is not None,
                "merge_phase": merge_phase,
                "status_label": status_label,
                "doc_status": doc_status,
                "suggested_doc_status": sug_status,
                "suggested_action": sug_action,
                "suggested_reason": sug_reason,
                "owner_text": tp.owner_text if tp else "",
                "reviewer_text": tp.reviewer_text if tp else "",
                "score_text": (tp.score_text if tp else "") if include_scores else "",
                "assignees": by_pr.get(num, []),
                "mainline": ml_row,
                "tracked": tp is not None,
                "note": tp.note if tp else "",
                "priority_tag": tp.priority_tag if tp else "",
                "dirty": bool(tp and tp.dirty),
                "alerts": alerts,
                "has_drift": has_drift,
                "needs_attention": needs_attention,
            }
        )

    if board.embedded_bitable is None:
        rows.sort(
            key=lambda r: (
                0 if r["tracked"] else 1,
                0 if r["state"] == "open" else 1,
                0 if r["armed"] else 1,
                0
                if (r["mainline"] and r["mainline"].get("alignment") == "critical_path")
                else 1,
                -int(r["number"]),
            )
        )

    # Identify unlisted open PRs that are P0, on a mainline critical path, or armed for merge,
    # so maintainers can spot planning gaps without polluting the 1:1 Scrum PR table.
    unlisted_candidates: list[
        tuple[tuple[int, int, int, float, int], dict[str, Any]]
    ] = []
    for pr in open_prs:
        if pr.number in seen or pr.is_draft:
            continue
        ev = evaluations.get(pr.number)
        cls = cls_map.get(pr.number)
        ml_row = pr_mainline_row(
            pr.number,
            roadmap,
            alignments,
            category_id=cls.effective_category if cls else None,
            topic_id=cls.effective_topic if cls else None,
        )
        is_armed = pr.number in arms
        is_p0 = bool(ev is not None and ev.tier == "P0")
        is_crit = bool(
            ml_row is not None and ml_row.get("alignment") == "critical_path"
        )
        if not (is_armed or is_p0 or is_crit):
            continue
        reasons: list[str] = []
        if is_armed:
            reasons.append("已入合并队列")
        if is_p0:
            reasons.append("P0 高优")
        if is_crit:
            reasons.append("主线核心路径")
        age_hours = (
            max(0.0, round((now - pr.created_at).total_seconds() / 3600.0, 1))
            if pr.created_at is not None
            else 0.0
        )
        unlisted_candidates.append(
            (
                (
                    0 if is_armed else 1,
                    0 if is_p0 else 1,
                    0 if is_crit else 1,
                    -(float(ev.total) if ev is not None else 0.0),
                    -pr.number,
                ),
                {
                    "number": pr.number,
                    "title": pr.title,
                    "ai_summary": (ev.summary or "").strip() if ev is not None else "",
                    "author": pr.author,
                    "is_internal": _is_internal_pr(pr, internal_logins, ""),
                    "tier": ev.tier if ev is not None else None,
                    "priority_score": round(float(ev.total), 1)
                    if ev is not None
                    else None,
                    "mainline": ml_row,
                    "age_hours": age_hours,
                    "reasons": reasons,
                },
            )
        )
    unlisted_candidates.sort(key=lambda item: item[0])
    unlisted_high_prio = [item[1] for item in unlisted_candidates[:12]]

    picker = [
        {"number": p.number, "title": p.title, "author": p.author}
        for p in sorted(open_prs, key=lambda x: -x.number)
    ]
    return rows, picker, unlisted_high_prio


def _pr_status_label(
    pr: PrSnapshot, rstate: ReviewState, ci_state: str, merge_phase: str
) -> str:
    if pr.state == PrState.MERGED:
        return "已合入"
    if pr.state == PrState.CLOSED:
        return "已关闭"
    if pr.is_draft:
        return "草稿"
    if merge_phase:
        phase_map = {
            "running": "调度CI运行中",
            "queued": "排队合入",
            "failed": "调度CI失败",
            "blocked": "合入受阻",
            "merging": "合入中",
        }
        return phase_map.get(merge_phase, f"调度:{merge_phase}")
    if ci_state == "failed":
        return "CI失败"
    if ci_state == "running":
        return "CI运行中"
    if pr.review_decision == "APPROVED" or (
        rstate == ReviewState.UP_TO_DATE
        and any(r.state == ReviewEventState.APPROVED for r in pr.reviews)
    ):
        return "已批准"
    if pr.review_decision == "CHANGES_REQUESTED":
        return "待修改"
    if rstate in (ReviewState.FOLLOWUP_REVIEW, ReviewState.APPROVED_NEW_COMMITS):
        return "待复审"
    if rstate == ReviewState.UP_TO_DATE or len(pr.reviews) > 0:
        return "评审中"
    if rstate == ReviewState.NEW_REVIEW:
        return "待评审"
    return "进行中"


async def _push_scrum_to_feishu(
    service: Service,
    repo: str,
    board: ScrumBoardState,
    roadmap: MainlineRoadmap | None,
    *,
    source_id: str | None = None,
    date_iso: str | None = None,
    include_release: bool = True,
    include_pr: bool = True,
    include_day: bool = True,
    force: bool = False,
    actor: str = "service",
) -> dict[str, Any]:
    """Push selected Scrum sections to the linked Feishu Docx/Wiki document."""
    if service.a.feishu is None:
        return {"ok": False, "conflict": False, "reason": "Feishu adapter not enabled"}
    st = await service.a.feishu.status()
    if not st.get("app_configured"):
        return {
            "ok": False,
            "conflict": False,
            "reason": "Feishu app credentials not configured",
        }
    src = _pick_scrum_source(roadmap, source_id or board.scrum_source_id)
    if src is None:
        return {
            "ok": False,
            "conflict": False,
            "reason": "No Feishu Scrum Docx/Wiki source linked for this repository",
        }
    ref = parse_feishu_url(src.url)
    if ref is None:
        return {"ok": False, "conflict": False, "reason": "Invalid Feishu document URL"}

    _, login_to_open, _, _ = await _member_maps(service, repo)
    dcfg = await load_digest_config(service.store, repo)
    lang = str(dcfg.get("language") or "zh")
    all_prs = await service.store.list_snapshots(repo, open_only=False)
    pr_urls = {p.number: p.url for p in all_prs if p.url}

    release_lines = (
        render_feishu_scrum_release_lines(
            board.release, login_to_open_id=login_to_open, language=lang
        )
        if include_release
        else None
    )
    bitable_updated = 0
    bitable_error: str | None = None
    pr_lines: list[dict[str, Any]] | None = None
    if include_pr:
        if board.embedded_bitable is not None:
            bt = board.embedded_bitable
            for idx, tp in enumerate(board.tracked_prs):
                if not tp.dirty and tp.record_id is not None:
                    continue
                fields: dict[str, Any] = {}
                if tp.record_id is None:
                    pr_url = (
                        pr_urls.get(tp.number)
                        or f"https://github.com/{repo}/pull/{tp.number}"
                    )
                    fields[bt.pr_field] = {"text": str(tp.number), "link": pr_url}
                    if tp.summary:
                        fields[bt.summary_field] = tp.summary
                if tp.doc_status:
                    fields[bt.status_field] = tp.doc_status
                if tp.owner_text or tp.record_id is not None:
                    fields[bt.owner_field] = tp.owner_text
                if tp.reviewer_text or tp.record_id is not None:
                    fields[bt.reviewer_field] = tp.reviewer_text
                fields[bt.comments_field] = tp.note
                try:
                    up = await service.a.feishu.upsert_bitable_record(
                        bt.app_token,
                        bt.table_id,
                        fields,
                        record_id=tp.record_id,
                    )
                except Exception as exc:
                    msg, _ = redact_secrets(str(exc))
                    bitable_error = f"PR #{tp.number}: {msg[:200]}"
                    break
                if up.get("ok"):
                    bitable_updated += 1
                    board.tracked_prs[idx] = tp.model_copy(
                        update={
                            "record_id": str(up.get("record_id") or tp.record_id or "")
                            or None,
                            "dirty": False,
                        }
                    )
            if bitable_error is not None:
                if bitable_updated:
                    await save_scrum_board(service, board)
                return {
                    "ok": False,
                    "conflict": False,
                    "bitable_updated": bitable_updated,
                    "reason": bitable_error,
                }
        else:
            focus_prs, _, _ = await _build_focus_prs(service, repo, board, roadmap)
            chosen = [r for r in focus_prs if r["tracked"] or r["state"] == "open"][:25]
            pr_payload = [
                {
                    "number": r["number"],
                    "title": r["title"],
                    "url": r["url"],
                    "status_label": r["status_label"],
                    "note": r["note"],
                    "mainline_title": (r["mainline"] or {}).get("mainline_title") or "",
                    "owners": [a["login"] for a in r["assignees"]] or [r["author"]],
                }
                for r in chosen
            ]
            pr_lines = render_feishu_scrum_pr_lines(
                repo, pr_payload, login_to_open_id=login_to_open
            )

    day_heading: str | None = None
    day_lines: list[dict[str, Any]] | None = None
    target_date = normalize_date_iso(date_iso or "") if date_iso else None
    if include_day and target_date:
        day = board.days.get(target_date) or ScrumDay(date=target_date)
        day_heading = format_feishu_date_heading(target_date)
        day_lines = render_feishu_scrum_day_lines(
            day,
            roadmap=roadmap,
            login_to_open_id=login_to_open,
            pr_urls=pr_urls,
            language=lang,
        )

    doc_write_needed = (
        release_lines is not None or pr_lines is not None or day_lines is not None
    )
    res: dict[str, Any] = {"ok": True, "revision": "", "updated_sections": []}
    if doc_write_needed:
        expected_rev = board.last_synced_revision or board.last_imported_revision
        try:
            res = await service.a.feishu.write_scrum_sections(
                ref,
                expected_revision=expected_rev,
                force=force,
                release_lines=release_lines,
                pr_lines=pr_lines,
                day_heading=day_heading,
                day_lines=day_lines,
            )
        except Exception as exc:
            if bitable_updated:
                await save_scrum_board(service, board)
            msg, _ = redact_secrets(str(exc))
            return {"ok": False, "conflict": False, "reason": msg[:260]}

        if not res.get("ok"):
            if bitable_updated:
                await save_scrum_board(service, board)
            return res

    now = service.a.clock.now()
    new_rev = str(res.get("revision") or "")
    board.scrum_source_id = src.id
    if new_rev:
        board.last_synced_revision = new_rev
        board.last_imported_revision = new_rev
    board.last_synced_at = now
    if include_day and target_date and target_date in board.days:
        board.days[target_date].feishu_synced_at = now
        if new_rev:
            board.days[target_date].feishu_revision = new_rev
    await save_scrum_board(service, board)

    # Refresh cached doc revision so periodic MainlineScan does not treat our own
    # write-back as an unrelated external change.
    cached = await load_cached_doc(service.store, repo, src.id)
    if cached is not None and new_rev:
        await service.store.set_state(
            DOC_CACHE_STATE.format(repo=repo, source_id=src.id),
            cached.model_copy(update={"revision": new_rev}).model_dump(mode="json"),
        )

    updated_sections = list(res.get("updated_sections") or [])
    if bitable_updated:
        updated_sections.append(f"pr_table:{bitable_updated}")
    await service.store.add_audit(
        AuditEntry(
            kind="scrum_sync",
            repo=repo,
            actor=actor,
            summary=(
                f"synced Scrum sections ({', '.join(updated_sections)}) "
                f"to Feishu doc '{src.title}'"
            ),
            data={
                "source_id": src.id,
                "revision": new_rev,
                "sections": updated_sections,
                "force": force,
            },
        )
    )
    return {
        "ok": True,
        "conflict": False,
        "source_id": src.id,
        "source_title": src.title,
        "revision": new_rev,
        "synced_at": now.isoformat(),
        "updated_sections": updated_sections,
        "bitable_updated": bitable_updated,
    }


def _norm_entry_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _compute_day_diff(
    board: ScrumBoardState, selected: str, day: ScrumDay
) -> dict[str, Any]:
    """Compare ``day`` against the most recent earlier Scrum date so the UI can
    highlight today's actual incremental progress instead of drowning in carried-over text."""
    earlier = sorted((d for d in board.days if d < selected), reverse=True)
    prev_date = earlier[0] if earlier else None
    if not prev_date:
        return {
            "prev_date": None,
            "new_entry_ids": [e.id for e in day.entries],
            "total_count": len(day.entries),
            "new_count": len(day.entries),
            "carried_count": 0,
        }
    prev_day = board.days.get(prev_date)
    prev_texts = (
        {_norm_entry_text(e.text) for e in prev_day.entries if e.text.strip()}
        if prev_day is not None
        else set()
    )
    new_ids = [e.id for e in day.entries if _norm_entry_text(e.text) not in prev_texts]
    return {
        "prev_date": prev_date,
        "new_entry_ids": new_ids,
        "total_count": len(day.entries),
        "new_count": len(new_ids),
        "carried_count": max(0, len(day.entries) - len(new_ids)),
    }


def _digest_state_key(repo: str, date_iso: str) -> str:
    return f"scrum_digest:{repo}:{date_iso}"


def _digest_fingerprint(day: ScrumDay, new_ids: list[str]) -> str:
    h = hashlib.sha256()
    h.update(f"{day.date}:{len(day.entries)}:{len(new_ids)}\n".encode())
    for e in day.entries:
        h.update(f"{e.id}|{e.kind}|{e.done}|{e.mainline_title}|{e.text}\n".encode())
    return h.hexdigest()[:16]


_SCRUM_DIGEST_PROMPT = """你是一名资深研发项目负责人，请根据本次 Scrum 站会的新增进展、阻塞项与待办事项，用简洁、信息密度高的中文提炼一份站会核心简报，帮助团队在 30 秒内掌握今日真正的变化。

要求：
1. `headline`：1 句话总结今天最重要的整体推进与关注焦点（不超过 60 字）。
2. `highlights`：提炼 4~8 条今天最关键的实际推进（包含关键实验指标、代码落地、PR 进展、真机验证等），去掉空泛和重复内容；尽量填清 `mainline`、`topic`、`owner`、`pr_numbers`。
3. `blockers`：提炼 0~5 条最需要立刻关注或协调的阻塞、失败 case、架构冲突或卡点。
4. `decisions`：提炼 0~4 条需要团队讨论/拍板或下一步重点跟进的决策项（每条一句话）。
5. 严格基于提供的 Scrum 文本，不要编造不存在的数据或 PR 编号。"""


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.get("/repos/{repo:path}/scrum")
    async def get_scrum_board(
        request: Request,
        repo: str,
        date: str | None = Query(default=None),
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_feishu_access(service, user, repo)
        roadmap = await service.knowledge.mainlines(repo)
        board = await load_scrum_board(service, repo)
        board = await _bootstrap_from_cache(service, repo, board, roadmap)

        today = service.a.clock.now().date().isoformat()
        available_dates = sorted({*board.days.keys(), today}, reverse=True)
        selected = (
            normalize_date_iso(date)
            if date
            else (
                today
                if today in board.days
                else (available_dates[0] if available_dates else today)
            )
        ) or today
        day = board.days.get(selected) or ScrumDay(date=selected)
        day_diff = _compute_day_diff(board, selected, day)
        fp = _digest_fingerprint(day, day_diff["new_entry_ids"])
        raw_digest = await service.store.get_state(_digest_state_key(repo, selected))
        ai_digest = (
            raw_digest
            if isinstance(raw_digest, dict) and raw_digest.get("headline")
            else None
        )
        if ai_digest is not None:
            ai_digest = {**ai_digest, "stale": ai_digest.get("fingerprint") != fp}
        acc = await access_of(service, user, repo)
        can_edit = acc.can(Grant.PROPOSE)
        can_see_scores = acc.can(Grant.SEE_SCORES)
        focus_prs, open_prs_picker, unlisted_high_prio = await _build_focus_prs(
            service, repo, board, roadmap, include_scores=can_see_scores
        )
        _, _, _, members = await _member_maps(service, repo)

        scrum_src = _pick_scrum_source(roadmap, board.scrum_source_id)
        scrum_sources = (
            [
                {
                    "id": s.id,
                    "title": s.title,
                    "url": s.url,
                    "kind": s.kind,
                    "role": s.role,
                    "write_back": s.write_back,
                    "last_revision": s.last_revision,
                    "last_synced_at": s.last_synced_at.isoformat()
                    if s.last_synced_at
                    else None,
                }
                for s in roadmap.sources
                if s.enabled and s.kind in ("docx", "wiki")
            ]
            if roadmap
            else []
        )
        feishu_st = (
            await service.a.feishu.status()
            if service.a.feishu is not None
            else {"app_configured": False, "webhook_configured": False}
        )

        return {
            "repo": repo,
            "today": today,
            "selected_date": selected,
            "available_dates": available_dates,
            "release": board.release.model_dump(mode="json"),
            "day": day.model_dump(mode="json"),
            "day_diff": day_diff,
            "ai_digest": ai_digest,
            "tracked_prs": [tp.model_dump(mode="json") for tp in board.tracked_prs],
            "embedded_bitable": board.embedded_bitable.model_dump(mode="json")
            if board.embedded_bitable
            else None,
            "focus_prs": focus_prs,
            "unlisted_high_prio": unlisted_high_prio,
            "open_prs_picker": open_prs_picker,
            "members": members,
            "auto_sync_feishu": board.auto_sync_feishu,
            "scrum_source": next(
                (s for s in scrum_sources if scrum_src and s["id"] == scrum_src.id),
                None,
            ),
            "scrum_sources": scrum_sources,
            "feishu_app_configured": bool(feishu_st.get("app_configured")),
            "last_imported_revision": board.last_imported_revision,
            "last_synced_revision": board.last_synced_revision,
            "last_synced_at": board.last_synced_at.isoformat()
            if board.last_synced_at
            else None,
            "can_edit": can_edit,
            "can_see_scores": can_see_scores,
        }

    @r.put("/repos/{repo:path}/scrum/day/{date}")
    async def save_scrum_day(
        request: Request,
        repo: str,
        date: str,
        body: ScrumDaySaveBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        day_iso = normalize_date_iso(date)
        if day_iso is None:
            raise HTTPException(422, f"invalid date {date!r}; expected YYYY-MM-DD")

        board = await load_scrum_board(service, repo)
        now = service.a.clock.now()
        clean_entries: list[ScrumEntry] = []
        for entry in body.entries:
            txt = entry.text.strip()
            if not txt:
                continue
            eid = entry.id.strip() or new_id("sc")
            clean_entries.append(
                entry.model_copy(
                    update={
                        "id": eid,
                        "text": txt,
                        "mainline_title": entry.mainline_title.strip(),
                        "subtopic": entry.subtopic.strip(),
                        "updated_by": entry.updated_by or user.login,
                        "updated_at": now,
                    }
                )
            )
        prev = board.days.get(day_iso)
        board.days[day_iso] = ScrumDay(
            date=day_iso,
            summary=body.summary.strip(),
            entries=clean_entries,
            updated_at=now,
            updated_by=user.login,
            feishu_synced_at=prev.feishu_synced_at if prev else None,
            feishu_revision=prev.feishu_revision if prev else None,
        )
        await save_scrum_board(service, board)
        return {
            "ok": True,
            "day": board.days[day_iso].model_dump(mode="json"),
        }

    @r.post("/repos/{repo:path}/scrum/day/{date}/generate-draft")
    async def generate_scrum_day_draft(
        request: Request,
        repo: str,
        date: str,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Generate a zero-latency daily Scrum draft from unfinished prior TODOs/blockers
        plus live GitHub PR activity (merged in last 48h, active review/CI PRs)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        day_iso = normalize_date_iso(date)
        if day_iso is None:
            raise HTTPException(422, f"invalid date {date!r}")

        now = service.a.clock.now()
        board = await load_scrum_board(service, repo)
        roadmap = await service.knowledge.mainlines(repo)
        day = board.days.get(day_iso) or ScrumDay(date=day_iso)
        existing_texts = {e.text.strip().lower() for e in day.entries}
        added: list[ScrumEntry] = []

        # 1. Carry forward open TODOs and blockers from the most recent earlier Scrum day
        earlier_dates = sorted([d for d in board.days if d < day_iso], reverse=True)
        if earlier_dates:
            prev_day = board.days[earlier_dates[0]]
            for item in prev_day.entries:
                if (
                    (item.kind == "todo" and not item.done) or item.kind == "blocker"
                ) and item.text.strip().lower() not in existing_texts:
                    added.append(
                        item.model_copy(
                            update={
                                "id": new_id("sc"),
                                "updated_by": user.login,
                                "updated_at": now,
                            }
                        )
                    )
                    existing_texts.add(item.text.strip().lower())

        # 2. Summarize recently merged PRs (last 48h) and failing/in-review focus PRs
        all_prs = await service.store.list_snapshots(repo, open_only=False)
        alignments = await load_alignments(service.store, repo)
        cls_map = {
            c.number: c for c in await service.store.list_pr_classifications(repo)
        }
        cutoff = now - timedelta(hours=48)
        for pr in sorted(all_prs, key=lambda p: p.updated_at, reverse=True):
            if pr.state == PrState.MERGED and pr.updated_at >= cutoff:
                cls = cls_map.get(pr.number)
                ml = pr_mainline_row(
                    pr.number,
                    roadmap,
                    alignments,
                    category_id=cls.effective_category if cls else None,
                    topic_id=cls.effective_topic if cls else None,
                )
                txt = f"已合入 PR #{pr.number} {pr.title}"
                if txt.lower() not in existing_texts:
                    added.append(
                        ScrumEntry(
                            id=new_id("sc"),
                            mainline_id=ml["mainline_id"] if ml else None,
                            mainline_title=ml["mainline_title"] if ml else "",
                            deliverable_id=ml["deliverable_id"] if ml else None,
                            text=txt,
                            kind="progress",
                            owners=[pr.author] if pr.author else [],
                            pr_numbers=[pr.number],
                            updated_by=user.login,
                            updated_at=now,
                        )
                    )
                    existing_texts.add(txt.lower())
                    if len(added) >= 20:
                        break

        day.entries.extend(added)
        day.updated_at = now
        day.updated_by = user.login
        board.days[day_iso] = day
        await save_scrum_board(service, board)
        return {
            "ok": True,
            "added": len(added),
            "day": day.model_dump(mode="json"),
        }

    @r.post("/repos/{repo:path}/scrum/day/{date}/ai-digest")
    async def generate_scrum_ai_digest(
        request: Request,
        repo: str,
        date: str,
        body: ScrumAiDigestBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Distill a day's incremental Scrum progress & blockers into a concise executive digest."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_feishu_access(service, user, repo)
        day_iso = normalize_date_iso(date)
        if day_iso is None:
            raise HTTPException(422, f"invalid date {date!r}; expected YYYY-MM-DD")

        board = await load_scrum_board(service, repo)
        day = board.days.get(day_iso) or ScrumDay(date=day_iso)
        if not day.entries:
            raise HTTPException(409, "no Scrum entries for this date")

        day_diff = _compute_day_diff(board, day_iso, day)
        fp = _digest_fingerprint(day, day_diff["new_entry_ids"])
        cache_key = _digest_state_key(repo, day_iso)
        if not body.force:
            cached = await service.store.get_state(cache_key)
            if isinstance(cached, dict) and cached.get("fingerprint") == fp:
                return {
                    "ok": True,
                    "cached": True,
                    "digest": {**cached, "stale": False},
                }

        new_set = set(day_diff["new_entry_ids"])
        # Build compact context grouped by mainline & nearest parent topic so the LLM
        # sees exact context without sending 250 lines of duplicate history.
        lines: list[str] = [
            f"Repository: {repo}",
            f"Scrum Date: {day_iso}"
            + (
                f" (comparing against previous Scrum {day_diff['prev_date']})"
                if day_diff["prev_date"]
                else ""
            ),
        ]
        last_topic = ""
        for e in day.entries:
            if (e.indent or 0) <= 1:
                last_topic = e.text.strip()[:80]
            is_new = e.id in new_set
            is_blocker = e.kind == "blocker"
            is_open_todo = e.kind == "todo" and not e.done
            if day_diff["prev_date"] and not (is_new or is_blocker or is_open_todo):
                continue
            tag = "NEW" if is_new else ("BLOCKER" if is_blocker else "TODO")
            ml = e.mainline_title or "General"
            owners = f" @{','.join(e.owners)}" if e.owners else ""
            prs = (
                f" PR:{','.join(f'#{n}' for n in e.pr_numbers)}" if e.pr_numbers else ""
            )
            topic_ctx = (
                f"[{last_topic}] "
                if last_topic and last_topic != e.text.strip()[:80]
                else ""
            )
            lines.append(f"- [{tag}][{ml}] {topic_ctx}{e.text}{owners}{prs}")

        profile = await service.profiles.active(repo)
        route = (
            profile.route(str(TaskKind.TRANSLATE), service.info.routing)
            if profile
            else service.settings.routing.get(str(TaskKind.TRANSLATE))
        ) or (
            profile.route(str(TaskKind.CHAT), service.info.routing)
            if profile
            else service.settings.routing.get(str(TaskKind.CHAT))
        )
        if route is None:
            raise HTTPException(500, "no agent route configured for Scrum digest")

        workdir = service.settings.scratch_dir / "scrum_digest"
        workdir.mkdir(parents=True, exist_ok=True)
        prompt = "\n\n".join(
            [
                _SCRUM_DIGEST_PROMPT,
                untrusted("scrum.daily_updates", "\n".join(lines), 45_000),
                schema_hint(ScrumAiDigest.model_json_schema()),
            ]
        )
        result = await service.a.agents.run(
            AgentTask(
                kind=TaskKind.TRANSLATE,
                prompt=prompt,
                workdir=workdir,
                mode="read_only",
                budget="quick",
                output_schema=ScrumAiDigest.model_json_schema(),
                repo=repo,
                job_id=new_id("run"),
                requested_by=user.login,
                untrusted_input=True,
            ),
            route,
            ScrumAiDigest,
        )
        if not result.ok or result.structured is None:
            raise HTTPException(
                502, f"Scrum AI digest failed: {result.error or 'no structured output'}"
            )
        digest_obj = ScrumAiDigest.model_validate(result.structured)
        saved = {
            **digest_obj.model_dump(mode="json"),
            "fingerprint": fp,
            "generated_at": service.a.clock.now().isoformat(),
            "generated_by": user.login,
            "prev_date": day_diff["prev_date"],
            "new_count": day_diff["new_count"],
        }
        await service.store.set_state(cache_key, saved)
        return {"ok": True, "cached": False, "digest": {**saved, "stale": False}}

    @r.put("/repos/{repo:path}/scrum/release")
    async def save_scrum_release(
        request: Request,
        repo: str,
        body: ScrumReleaseSaveBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        board = await load_scrum_board(service, repo)
        board.release = body.release
        await save_scrum_board(service, board)
        return {"ok": True, "release": board.release.model_dump(mode="json")}

    @r.put("/repos/{repo:path}/scrum/tracked-prs")
    async def save_scrum_tracked_prs(
        request: Request,
        repo: str,
        body: ScrumTrackedPrsSaveBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        board = await load_scrum_board(service, repo)
        prev_by_num = {tp.number: tp for tp in board.tracked_prs}
        seen: set[int] = set()
        deduped: list[ScrumTrackedPr] = []
        for tp in body.tracked_prs:
            if tp.number in seen:
                continue
            seen.add(tp.number)
            old = prev_by_num.get(tp.number)
            changed = old is None or (
                old.note != tp.note
                or old.doc_status != tp.doc_status
                or old.owner_text != tp.owner_text
                or old.reviewer_text != tp.reviewer_text
                or old.summary != tp.summary
            )
            deduped.append(
                tp.model_copy(
                    update={
                        "record_id": tp.record_id or (old.record_id if old else None),
                        "dirty": tp.dirty or changed or (old.dirty if old else False),
                    }
                )
            )
        board.tracked_prs = deduped
        await save_scrum_board(service, board)
        return {
            "ok": True,
            "tracked_prs": [tp.model_dump(mode="json") for tp in board.tracked_prs],
        }

    @r.post("/repos/{repo:path}/scrum/tracked-prs/align-status")
    async def align_scrum_tracked_prs_status(
        request: Request,
        repo: str,
        body: ScrumAlignStatusBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Align Scrum table ``doc_status`` values with live Auto-Maintainer / GitHub state."""
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        roadmap = await service.knowledge.mainlines(repo)
        board = await load_scrum_board(service, repo)
        board = await _bootstrap_from_cache(service, repo, board, roadmap)
        focus_prs, _, _ = await _build_focus_prs(service, repo, board, roadmap)
        by_num = {r["number"]: r for r in focus_prs}
        target_set = set(body.numbers) if body.numbers is not None else None

        updated = 0
        removed = 0
        next_rows: list[ScrumTrackedPr] = []
        seen_tracked: set[int] = set()
        for tp in board.tracked_prs:
            seen_tracked.add(tp.number)
            info = by_num.get(tp.number)
            in_scope = target_set is None or tp.number in target_set
            if info is not None and in_scope:
                action = info.get("suggested_action") or ""
                if action == "remove" and body.remove_closed:
                    removed += 1
                    continue
                if action == "update_status":
                    next_status = str(info.get("suggested_doc_status") or "").strip()
                    if next_status and next_status != tp.doc_status:
                        next_rows.append(
                            tp.model_copy(
                                update={"doc_status": next_status, "dirty": True}
                            )
                        )
                        updated += 1
                        continue
            next_rows.append(tp)

        # Also materialize any fallback (unpinned) focus PRs shown in the table so
        # aligning them persists their status just like manual single-row edits.
        for info in focus_prs:
            num = info["number"]
            if num in seen_tracked:
                continue
            if target_set is not None and num not in target_set:
                continue
            if info.get("suggested_action") != "update_status":
                continue
            next_status = str(info.get("suggested_doc_status") or "").strip()
            if not next_status:
                continue
            next_rows.append(
                ScrumTrackedPr(
                    number=num,
                    summary=str(info.get("summary") or info.get("title") or "")[:600],
                    doc_status=next_status,
                    owner_text=str(info.get("owner_text") or info.get("author") or "")[
                        :160
                    ],
                    reviewer_text=str(info.get("reviewer_text") or "")[:200],
                    note=str(info.get("note") or "")[:2000],
                    pinned=True,
                    dirty=True,
                )
            )
            seen_tracked.add(num)
            updated += 1

        if updated or removed:
            board.tracked_prs = next_rows[:MAX_SCRUM_TRACKED_PRS]
            await save_scrum_board(service, board)
        return {
            "ok": True,
            "updated": updated,
            "removed": removed,
            "tracked_prs": [tp.model_dump(mode="json") for tp in board.tracked_prs],
        }

    @r.put("/repos/{repo:path}/scrum/prefs")
    async def save_scrum_settings(
        request: Request,
        repo: str,
        body: ScrumSettingsBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        board = await load_scrum_board(service, repo)
        if body.auto_sync_feishu is not None:
            board.auto_sync_feishu = body.auto_sync_feishu
        if body.scrum_source_id is not None:
            board.scrum_source_id = body.scrum_source_id.strip() or None
        await save_scrum_board(service, board)
        return {
            "ok": True,
            "auto_sync_feishu": board.auto_sync_feishu,
            "scrum_source_id": board.scrum_source_id,
        }

    @r.post("/repos/{repo:path}/scrum/feishu/pull")
    async def pull_scrum_from_feishu(
        request: Request,
        repo: str,
        body: ScrumFeishuPullBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        if service.a.feishu is None:
            raise HTTPException(400, "Feishu adapter is not enabled")
        roadmap = await service.knowledge.mainlines(repo)
        board = await load_scrum_board(service, repo)
        src = _pick_scrum_source(roadmap, body.source_id or board.scrum_source_id)
        if src is None:
            raise HTTPException(
                404, "No Feishu Scrum document linked for this repository"
            )
        ref = parse_feishu_url(src.url)
        if ref is None:
            raise HTTPException(422, "Invalid Feishu document URL")

        try:
            doc = await service.a.feishu.fetch_doc(ref, source_id=src.id)
        except Exception as exc:
            msg, _ = redact_secrets(str(exc))
            raise HTTPException(
                502, f"Failed to read Feishu Scrum doc: {msg[:240]}"
            ) from exc

        await service.store.set_state(
            DOC_CACHE_STATE.format(repo=repo, source_id=src.id),
            doc.model_dump(mode="json"),
        )
        open_to_login, _, known, _ = await _member_maps(service, repo)
        aliases = await service.store.list_aliases()
        rel, parsed_days, pr_nums = parse_feishu_scrum_markdown(
            doc.markdown,
            repo=repo,
            roadmap=roadmap,
            aliases=aliases,
            known_logins=known,
            open_id_to_login=open_to_login,
        )
        if rel.theme:
            board.release.theme = rel.theme
        if rel.release_manager:
            board.release.release_manager = rel.release_manager
        if rel.code_freeze_date:
            board.release.code_freeze_date = rel.code_freeze_date
        if rel.release_date:
            board.release.release_date = rel.release_date
        if rel.milestones:
            board.release.milestones = rel.milestones

        overwrite_iso = (
            normalize_date_iso(body.overwrite_date) if body.overwrite_date else None
        )
        for d_iso, pday in parsed_days.items():
            if (
                overwrite_iso == d_iso
                or d_iso not in board.days
                or not board.days[d_iso].entries
                and pday.entries
            ):
                board.days[d_iso] = pday

        existing_nums = {tp.number for tp in board.tracked_prs}
        bt_ref, bt_count = await _sync_embedded_bitable(service, repo, board, src)
        if bt_ref is None:
            for n in pr_nums:
                if n not in existing_nums:
                    board.tracked_prs.append(ScrumTrackedPr(number=n, pinned=True))
                    existing_nums.add(n)

        board.scrum_source_id = src.id
        if doc.revision:
            board.last_imported_revision = doc.revision
            board.last_synced_revision = doc.revision
        await save_scrum_board(service, board)
        return {
            "ok": True,
            "source_id": src.id,
            "source_title": doc.title or src.title,
            "revision": doc.revision,
            "days_imported": sorted(parsed_days.keys(), reverse=True),
            "prs_found": bt_count if bt_ref is not None else len(pr_nums),
            "bitable_title": bt_ref.title if bt_ref else "",
        }

    @r.post("/repos/{repo:path}/scrum/feishu/push")
    async def push_scrum_to_feishu(
        request: Request,
        repo: str,
        body: ScrumFeishuPushBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        roadmap = await service.knowledge.mainlines(repo)
        board = await load_scrum_board(service, repo)
        return await _push_scrum_to_feishu(
            service,
            repo,
            board,
            roadmap,
            source_id=body.source_id,
            date_iso=body.date,
            include_release=body.include_release,
            include_pr=body.include_pr,
            include_day=body.include_day,
            force=body.force,
            actor=user.login,
        )

    @r.post("/repos/{repo:path}/mainlines/{mainline_id}/progress")
    async def update_mainline_progress(
        request: Request,
        repo: str,
        mainline_id: str,
        body: MainlineProgressUpdateBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Quick inline update for a mainline's progress log, timeline dates, milestones,
        status, manual progress calibration, or deliverable status (routed through ConfigGate)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_propose(service, user, repo)
        await require_feishu_access(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no active profile yet")
        roadmap = await service.knowledge.mainlines(repo)
        if roadmap is None:
            raise HTTPException(404, "no roadmap configured yet")
        target = roadmap.mainline(mainline_id)
        if target is None:
            raise HTTPException(404, f"mainline {mainline_id!r} not found")

        now = service.a.clock.now()
        today = normalize_date_iso(body.date or "") or now.date().isoformat()
        updated_ml = target.model_copy(deep=True)
        if body.status is not None:
            updated_ml.status = body.status
        if body.clear_progress_override:
            updated_ml.progress_override = None
        elif body.progress_override is not None:
            updated_ml.progress_override = body.progress_override
        if body.start_date is not None:
            updated_ml.start_date = normalize_date_iso(body.start_date) or None
        if body.target_date is not None:
            updated_ml.target_date = normalize_date_iso(body.target_date) or None
        if body.milestones is not None:
            updated_ml.milestones = body.milestones
        if body.deliverable_updates:
            by_id = {u.id: u for u in body.deliverable_updates}
            for idx, d in enumerate(updated_ml.deliverables):
                patch = by_id.get(d.id)
                if patch is None:
                    continue
                upd: dict[str, Any] = {}
                if patch.doc_status is not None:
                    upd["doc_status"] = patch.doc_status.strip()
                if patch.owner is not None:
                    upd["owner"] = patch.owner.strip() or None
                if patch.due_date is not None:
                    upd["due_date"] = normalize_date_iso(patch.due_date) or None
                if patch.critical_path is not None:
                    upd["critical_path"] = patch.critical_path
                if upd:
                    updated_ml.deliverables[idx] = d.model_copy(update=upd)
        if body.summary.strip():
            updated_ml.progress_updates = [
                MainlineProgressUpdate(
                    id=new_id("upd"),
                    date=today,
                    author=user.login,
                    summary=body.summary.strip(),
                    status=body.status,
                    progress_pct=body.progress_override,
                    pr_numbers=body.pr_numbers[:20],
                    created_at=now,
                ),
                *updated_ml.progress_updates,
            ][:60]

        next_mainlines = [
            updated_ml if m.id == mainline_id else m for m in roadmap.mainlines
        ]
        next_roadmap = roadmap.model_copy(
            update={
                "mainlines": next_mainlines,
                "updated_at": now,
                "updated_by": user.login,
            }
        )
        applied, reason, change = await _commit_roadmap(
            service,
            repo,
            profile,
            user,
            next_roadmap,
            f"Update mainline progress ({updated_ml.title}) for {repo}",
        )
        return {
            "applied": applied,
            "reason": reason,
            "change": change,
            "mainline": updated_ml.model_dump(mode="json"),
        }

    return r
