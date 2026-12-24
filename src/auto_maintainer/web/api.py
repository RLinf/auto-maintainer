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

"""The dashboard API (design 5.13).

Viewing a repository needs write access to it. Changing its configuration goes
through the configuration gate, which checks the user's live permission against
the approved profile's ``access.configure``. Agents' questions about a repository
are answered by its maintainers; questions outside any repository by operators.
"""

from __future__ import annotations

import asyncio
import dataclasses
import difflib
import json
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..domain.access import ROLE_NAMES, Effective, Grant
from ..domain.actions import (
    Action,
    ActionKind,
    ActionStatus,
    ApprovePrPayload,
    ApproveRunsPayload,
    Autonomy,
    CodeMergePayload,
    CodeUpdatePayload,
    LabelPayload,
    LabReproducePayload,
    MemoryChangePayload,
    MergePayload,
    PrEditPayload,
    Proposal,
    ProposalState,
    Provenance,
    RequestReviewersPayload,
    RerunPayload,
    ServiceDeployPayload,
    ThreadResolvePayload,
    UpdateBranchPayload,
    make_action,
)
from ..domain.agents import (
    AgentAnswer,
    AgentQuestion,
    QuestionState,
    SkillInfo,
    quota_below_reserve,
)
from ..domain.approvals import (
    ApprovalStatus,
    approval_status,
    approval_summary,
    approved_at_head,
    completeness,
)
from ..domain.branch_ci import (
    BranchCiSnapshot,
    branch_ci_state_key,
    branch_failing_checks,
    branch_rerun_targets,
    commit_web_url,
)
from ..domain.codeowners import (
    CodeOwnerReport,
    OwnerRule,
    code_owner_report,
)
from ..domain.diffs import commentable
from ..domain.dispatch import is_bot_login
from ..domain.events import Event, EventKind
from ..domain.forges import all_infos, default_forge
from ..domain.ids import check_login, check_repo, new_id, same_commit
from ..domain.labs import FIX_CI_SESSION, owns, time_limit, unusable
from ..domain.memory import (
    MemoryChange,
    MemoryChangeState,
    Signal,
    SignalKind,
    lock_path,
    profile_path,
    repo_dir,
    repos_of_path,
)
from ..domain.merge_gate import MergeArm, evaluate_merge_gate, squash_message
from ..domain.merge_schedule import (
    ACTIVE,
    ScheduleState,
    next_position,
    ordered,
    skip_key,
    state_key,
)
from ..domain.permissions import Permission
from ..domain.pr_activity import (
    build_issue_activity,
    build_pr_activity,
    build_star_history,
)
from ..domain.profile import Conditions, RepoProfile, Review
from ..domain.records import (
    ActionRecord,
    AgentRunRecord,
    AuditEntry,
    JobStatus,
    PrAssignee,
    PrRole,
)
from ..domain.review import (
    FollowupResult,
    ReviewQuality,
    ReviewResult,
    classify_review_state,
    filter_followup_findings,
    filter_review_findings,
    render_followup,
    render_review,
    review_chain,
    review_quality,
)
from ..domain.review_progress import checks_key, load_checks, review_progress
from ..domain.run_ci import (
    ci_view,
    latest_checks,
    plan_run_ci,
    service_pr_ci,
    service_pr_merge_blocker,
)
from ..domain.scoring import Evaluation, priority_key, recompute
from ..domain.secrets import redact_secrets
from ..domain.settings import (
    DEFAULT_SERVICE_ACCOUNT,
    effective_agents,
    effective_service_accounts,
    service_account_key,
)
from ..domain.snapshot import (
    IssueTimelineEntry,
    Mergeable,
    PrSnapshot,
    PrState,
    PrTimelineEntry,
    ReviewEventState,
    StarHistoryRaw,
    comment_excerpt,
    comment_url,
    find_thread_comment,
)
from ..playbooks.base import author_is_team
from ..playbooks.ci_automation import load_prior_failure
from ..playbooks.ci_doctor import failing_checks
from ..playbooks.evaluate import haystack, rubric_of
from ..playbooks.hygiene import hygiene_key
from ..playbooks.prompts import DEFAULT_QUALITY_GUIDE, DEFAULT_WRITING_GUIDE
from ..playbooks.quality import (
    assessed_qualities,
    assessed_quality,
    quick_lessons,
    quick_misses,
    quick_qualities,
    quick_quality,
)
from ..profiles.gate import GateDecision
from ..profiles.layers import ProfileError, parse_yaml
from ..profiles.lock import parse_lock, profile_diff
from ..profiles.skills import (
    check_skill_choice,
    repository_skills,
    review_skill_in_use,
    service_skills,
)
from ..service import Service
from .auth import User, current_user
from .feishu_access import (
    can_see_feishu,
    is_feishu_memory_path,
    require_feishu_access,
)

OWNER_ONLY_AUTOMATION = (
    "only the service's owner changes when reviews start on their own: they run on "
    "the service's agents and test machines"
)
PERMISSION_TTL = timedelta(minutes=30)
"""The oldest kept permission a view shows (``service.VIEW_STALE_LIMIT``): past it,
the view reads it again first."""
PERMISSION_REFRESH = timedelta(minutes=7)
"""From this age a view still shows the kept permission at once, and it is read again
in the background, so pages people keep open never wait for the forge."""
REFUSAL_RECHECK = timedelta(seconds=10)
"""A refusal is read again before it is shown (``permission(recheck=True)``) unless
the kept permission is younger than this, so one page's requests share one read."""

log = logging.getLogger(__name__)
T = TypeVar("T")


async def start_evaluations(
    service: Service, login: str, targets: list[tuple[str, int]], source: str
) -> list[dict[str, Any]]:
    """Score each PR's priority again on request, every dimension, with the
    repository's lessons as they are now: at most ``MAX_EVALUATIONS``, skipping
    repositories whose priority is off, and joining a re-score already running for
    a PR instead of starting another. The jobs share a ``batch`` id, which the
    dashboard counts their progress by. The caller checks the user may view each one."""
    batch = new_id("batch")
    manual: dict[tuple[str | None, int | None], Any] = {}
    for job in await service.store.list_jobs(
        [JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING], limit=5000
    ):
        if job.playbook == "evaluate" and ":manual:" in job.key:
            manual[(job.repo, job.number)] = job
    out = []
    for repo, number in targets[:MAX_EVALUATIONS]:
        item: dict[str, Any] = {"repo": repo, "number": number}
        profile = await service.profiles.active(repo)
        if profile is None or not profile.priority.enabled:
            out.append({**item, "run": "skip", "reason": "priority is off here"})
            continue
        running = manual.get((repo, number))
        if running is not None:
            first = running.events[0].get("id") if running.events else None
            out.append({**item, "run": "joined", "event": first or running.id})
            continue
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={"command": "evaluate", "by": login, "batch": batch},
            source=source,
        )
        await service.bus.publish(event)
        out.append({**item, "run": "evaluate", "event": event.id})
    return out


def _memory_write_failed(error: str) -> str:
    return (
        "The approval is recorded, but writing it to the memory repo failed: "
        f"{redact_secrets(error)[0]}. Approve again to retry."
    )


async def _profile_changes(
    service: Service, change: MemoryChange
) -> list[dict[str, Any]]:
    """For each repository whose lock ``change`` writes: the approved profile and the
    one the change would lock, so the dashboard can show what changes in words."""
    out = []
    for repo in change.repos:
        path = lock_path(repo)
        try:
            new = parse_lock(change.files.get(path), path)
            old = await service.profiles.lock(repo)
        except ProfileError:
            continue
        if new is not None:
            out.append(
                {
                    "repo": repo,
                    "before": old.profile if old else None,
                    "after": new.profile,
                }
            )
    return out


async def _file_diffs(
    service: Service,
    change: MemoryChange,
    cache: dict[str, str | None] | None = None,
) -> dict[str, str]:
    """Unified diff of each file in ``change`` against its current text in memory."""
    diffs: dict[str, str] = {}
    for path, after in change.files.items():
        if cache is not None and path in cache:
            before = cache[path]
        else:
            before = await service.a.memory.read_text(path)
            if cache is not None:
                cache[path] = before
        diffs[path] = "\n".join(
            difflib.unified_diff(
                (before or "").splitlines(),
                (after or "").splitlines(),
                fromfile="/dev/null" if before is None else f"a/{path}",
                tofile="/dev/null" if after is None else f"b/{path}",
                lineterm="",
            )
        )
    return diffs


async def _merge_memory(merge: Awaitable[T]) -> T:
    """Await an approval that writes to the memory repo, turning a failed write into
    a 502 that says so; ``ValueError`` (the change is not open) passes through."""
    try:
        return await merge
    except (HTTPException, ValueError):
        raise
    except Exception as e:
        log.exception("writing a memory change failed")
        raise HTTPException(502, _memory_write_failed(str(e))) from e


SKILLS_TTL = 600.0
"""How long a repository's skills, read from its default branch, are kept (seconds)."""
_SKILLS: dict[str, tuple[float, list[SkillInfo]]] = {}


_SKILL_READS: dict[str, asyncio.Future[list[SkillInfo]]] = {}


async def repo_skills_of(
    service: Service, repo: str, *, refresh: bool = False
) -> list[SkillInfo]:
    """The repository's own skills on its default branch, never older than
    ``SKILLS_TTL``: in its last part they are shown at once while they are read again
    in the background, unless the caller asks to ``refresh``. Views that ask at once
    share one read."""
    now = time.monotonic()
    kept = _SKILLS.get(repo)
    if kept and not refresh and now - kept[0] < SKILLS_TTL * 0.7:
        return kept[1]
    reading = _SKILL_READS.get(repo)
    if reading is None:

        async def read() -> list[SkillInfo]:
            try:
                found = await repository_skills(service.a.forge, repo)
            except Exception:
                log.exception("reading %s's skills failed", repo)
                return kept[1] if kept else []
            _SKILLS[repo] = (time.monotonic(), found)
            return found

        reading = asyncio.ensure_future(read())
        _SKILL_READS[repo] = reading
        reading.add_done_callback(lambda _: _SKILL_READS.pop(repo, None))
    if kept and not refresh and now - kept[0] < SKILLS_TTL:
        return kept[1]
    return await asyncio.shield(reading)


async def review_setup(
    service: Service, repo: str, profile: RepoProfile, *, refresh: bool = False
) -> dict[str, Any]:
    """How the repository's PRs are reviewed: the skill the profile names, what a
    review follows under it, the skills to choose from, the maintainers' own
    instructions, and whether nobody chose yet while the repository has no review
    skill of its own (``needs_choice``)."""
    own = await repo_skills_of(service, repo, refresh=refresh)
    ours = service_skills(Path(service.settings.skills_dir))
    kind, skill = review_skill_in_use(profile, own)
    default = Review.model_fields["skill"].default
    named = profile.review.skill.split(":", 1)[1]
    return {
        "skill": profile.review.skill,
        "default_skill": default,
        "instructions": profile.review.instructions,
        "in_use": {
            "kind": kind,
            "name": skill.name if skill else named,
            "path": skill.path if skill else "",
        },
        "repo_skills": [{**s.model_dump(), "reviews": s.reviews} for s in own],
        "service_skills": [s.model_dump() for s in ours],
        "needs_choice": profile.review.skill == default
        and kind == "service"
        and not (profile.review.instructions or "").strip(),
    }


MAX_DIFF = 2_000_000
"""Recent PR diffs by (repo, number, head SHA); a head never changes its diff."""


async def _run_now(
    service: Service, user: User, action: Action, *, as_them: bool = False
) -> ActionRecord:
    """Submit ``action`` as drafted for ``user`` and approve it as them at once: a
    button a person pressed. The policy decides again on approval, so a pause, a
    budget, or a hard limit can still hold or deny it; the record says which. With
    ``as_them``, it runs with their own GitHub account."""
    record = await service.pipeline.submit(action)
    if record.status == ActionStatus.PROPOSED:
        proposal = next(
            (
                p
                for p in await service.store.list_proposals(
                    ProposalState.PENDING, action.repo
                )
                if p.action_id == record.action.id
            ),
            None,
        )
        if proposal is not None:
            try:
                await service.pipeline.approve(
                    proposal.id, user.login, post_as=user.login if as_them else None
                )
            except ValueError as e:
                raise HTTPException(409, str(e)) from e
    return await service.store.get_action(record.action.id) or record


OUTCOME_WAIT_SECONDS = 20.0
"""How long a press waits for its action to run before it answers with the action
still running (``queued`` or ``intent``)."""


async def _outcome(
    service: Service, record: ActionRecord, timeout: float = OUTCOME_WAIT_SECONDS
) -> ActionRecord:
    """``record`` once its action ran, or as it stands after ``timeout`` seconds: an
    approved action waits in its repository's queue, so ``_run_now`` returns before
    the forge answers, and a press should report how it went, errors included."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (
        record.status in (ActionStatus.QUEUED, ActionStatus.INTENT)
        and loop.time() < deadline
    ):
        await asyncio.sleep(0.2)
        record = await service.store.get_action(record.action.id) or record
    return record


def _is_merge_conflict(record: ActionRecord) -> bool:
    """Whether a branch update failed because the forge reported a merge
    conflict (for example GitHub 422 while ``mergeable`` was still ``UNKNOWN``),
    rather than permissions, a moved head, or an outage."""
    return (
        record.status == ActionStatus.FAILED
        and record.error is not None
        and "merge conflict" in record.error.lower()
    )


USAGE_RUNS = 20_000
"""The most runs a usage summary reads; the answer says when it hit this."""


def _usage_part() -> dict[str, Any]:
    return {
        "runs": 0,
        "failed": 0,
        "tokens": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": None,
    }


def _add_part(part: dict[str, Any], run: AgentRunRecord) -> None:
    """Count ``run`` into ``part``; a cost adds up only from runs that report one."""
    part["runs"] += 1
    part["failed"] += 0 if run.ok else 1
    if "tokens" in part:
        part["tokens"] += run.input_tokens + run.output_tokens
    part["input_tokens"] += run.input_tokens
    part["cached_input_tokens"] += run.cached_input_tokens
    part["output_tokens"] += run.output_tokens
    if run.cost_usd is not None:
        part["cost_usd"] = (part["cost_usd"] or 0.0) + run.cost_usd


def _usage_row(login: str | None) -> dict[str, Any]:
    """A usage row: totals, and the same per task kind (``by_kind``: the activity
    when the run names one), per agent, per repository (``""`` for none), and per
    day (UTC) and task kind (``by_day``: tokens)."""
    row = _usage_part()
    del row["tokens"]
    return {
        "login": login,
        **row,
        "seconds": 0.0,
        "last_at": None,
        "by_kind": {},
        "by_runtime": {},
        "by_repo": {},
        "by_day": {},
    }


def _add_usage(row: dict[str, Any], run: AgentRunRecord) -> None:
    """Count ``run`` into a usage row (``_usage_row``)."""
    _add_part(row, run)
    row["seconds"] += run.duration_seconds
    at = run.created_at.isoformat()
    if row["last_at"] is None or at > row["last_at"]:
        row["last_at"] = at
    kind = run.activity or run.task_kind
    for key, value in (
        ("by_kind", kind),
        ("by_runtime", run.runtime),
        ("by_repo", run.repo or ""),
    ):
        _add_part(row[key].setdefault(value, _usage_part()), run)
    day = row["by_day"].setdefault(run.created_at.date().isoformat(), {})
    day[kind] = day.get(kind, 0) + run.input_tokens + run.output_tokens


def assignee_row(a: PrAssignee) -> dict[str, Any]:
    return {
        "login": a.login,
        "role": a.role,
        "kind": a.kind,
        "by": a.by,
        "at": a.at.isoformat(),
    }


UNSCORED: dict[str, Any] = {
    "tier": None,
    "total": None,
    "summary": "",
    "scores": {},
    "quality": None,
    "quick_quality": None,
}
"""A PR row's internal scores, as shown to who may not see them (design 2.7)."""


def row_holds(row: dict[str, Any], login: str, role: str) -> bool:
    """Whether ``login`` holds ``role`` among a PR row's ``assignees``."""
    return any(
        a["role"] == role and a["login"].lower() == login for a in row["assignees"]
    )


async def pr_rows(service: Service, name: str) -> list[dict[str, Any]]:
    """Every open PR of ``name`` as the PR list shows it, for everyone: each viewer's
    filters, and the scores they may not see, are applied to these
    (``GET /api/prs``). ``_rank`` orders them."""
    on_pr: dict[tuple[str, int], list[PrAssignee]] = {}
    for a in await service.store.list_assignees(name):
        on_pr.setdefault((a.repo, a.number), []).append(a)
    out: list[dict[str, Any]] = []
    profile = await service.profiles.active(name)
    if profile is None:
        return []
    snapshots = await service.store.list_snapshots(name)
    if not snapshots:
        return []
    ids = service.info.identities | set(profile.people.review_identities)
    rubric = rubric_of(profile)
    evaluations = {ev.number: ev for ev in await service.store.list_evaluations(name)}
    kept: list[tuple[PrSnapshot, Any, Evaluation | None, list[PrAssignee]]] = []
    own = await service.posted_as_people(name)
    for pr in snapshots:
        cls = classify_review_state(
            pr,
            ids,
            profile.comments.legacy_markers,
            profile.scope.include_drafts,
            own_actions=own,
        )
        ev = evaluations.get(pr.number)
        assignees = on_pr.get((name, pr.number), [])
        kept.append((pr, cls, ev, assignees))
    if not kept:
        return []
    numbers = [pr.number for pr, _, _, _ in kept]
    approvers = [
        r.author
        for pr, _, _, _ in kept
        for r in pr.reviews
        if r.state == ReviewEventState.APPROVED
        and r.author.lower() != pr.author.lower()
    ]
    from ..playbooks.classify import resolve_taxonomy
    from ..playbooks.mainline_sync import load_alignments
    from .mainlines import pr_mainline_row
    from .taxonomy import classification_row

    (
        activity,
        quality,
        quicks,
        check_states,
        info,
        perms,
        cls_list,
        topics_list,
        (taxonomy, _),
        roadmap,
        alignments,
    ) = await asyncio.gather(
        review_activity(service, name),
        review_qualities(service, name),
        quick_qualities(service.store, name, numbers),
        service.store.get_states([checks_key(name, n) for n in numbers]),
        service.view_repo(name),
        permissions_of(service, name, approvers),
        service.store.list_pr_classifications(name),
        service.store.list_pr_topics(name, active_only=True),
        resolve_taxonomy(service.knowledge, service.store, name),
        service.knowledge.mainlines(name),
        load_alignments(service.store, name),
    )
    cls_by_num = {c.number: c for c in cls_list}
    topics_by_id = {tp.id: tp for tp in topics_list}
    owner_rules = _OwnerRules(service, name, profile.people.codeowners)
    for pr, cls, ev, assignees in kept:
        pr_cls = cls_by_num.get(pr.number)
        out.append(
            {
                "repo": name,
                "number": pr.number,
                "title": pr.title,
                "author": pr.author,
                "url": pr.url,
                "head": pr.head_sha[:7],
                "labels": pr.labels,
                "draft": pr.is_draft,
                "created_at": pr.created_at,
                "updated_at": pr.updated_at,
                "review_state": cls.state,
                "reviewed_sha": (cls.reviewed_sha or "")[:7],
                "_rank": priority_key(ev, rubric),
                "assignees": [assignee_row(a) for a in assignees],
                "progress": await _progress_row(
                    service,
                    name,
                    pr,
                    assignees,
                    owner_rules,
                    checks_data=check_states.get(checks_key(name, pr.number)),
                    has_checks=True,
                    info=info,
                    perms=perms,
                ),
                "tier": ev.tier if ev else None,
                "total": ev.total if ev else None,
                "summary": ev.summary if ev else "",
                "scores": ev.scores if ev else {},
                "review_trigger": profile.review.trigger,
                "review_activity": activity.get(pr.number, {}),
                "quality": quality[pr.number].model_dump(mode="json")
                if pr.number in quality
                else None,
                "quick_quality": quicks[pr.number].model_dump(mode="json")
                if pr.number in quicks
                else None,
                "classification": classification_row(pr_cls, taxonomy, topics_by_id),
                "mainline": pr_mainline_row(
                    pr.number,
                    roadmap,
                    alignments,
                    category_id=pr_cls.effective_category if pr_cls else None,
                    topic_id=pr_cls.effective_topic if pr_cls else None,
                ),
            }
        )
    return out


def holds(assignees: list[PrAssignee], login: str, role: str) -> bool:
    """Whether ``login`` holds ``role`` among a PR's ``assignees``."""
    return any(a.role == role and a.login.lower() == login.lower() for a in assignees)


async def read_codeowners(
    service: Service, repo: str, path: str | None, ref: str | None = None
) -> tuple[str | None, list[OwnerRule]]:
    """The CODEOWNERS file that governs ``repo`` at ``ref`` (the default branch when
    ``None``): the profile's ``people.codeowners`` when it names one, else the first
    of the forge's places that has one; with its rules, or ``(None, [])``."""
    return await service.view_codeowners(repo, path, ref)


class _OwnerRules:
    """A repository's CODEOWNERS rules by base branch, read once per listing."""

    def __init__(self, service: Service, repo: str, path: str | None) -> None:
        self.service, self.repo, self.path = service, repo, path
        self._rules: dict[str, list[OwnerRule]] = {}

    async def of(self, base: str) -> list[OwnerRule]:
        if base not in self._rules:
            _, self._rules[base] = await read_codeowners(
                self.service, self.repo, self.path, base
            )
        return self._rules[base]


async def _progress_row(
    service: Service,
    repo: str,
    pr: PrSnapshot,
    assignees: list[PrAssignee],
    rules: _OwnerRules,
    *,
    checks_data: Any = None,
    has_checks: bool = False,
    info: Any = None,
    perms: dict[str, Permission] | None = None,
) -> dict[str, Any]:
    """A PR's review progress for its row: the same numbers its page shows (the
    comment checks' findings counted, approvals by the branch's rules), in short."""
    raw = (
        checks_data
        if has_checks
        else await service.store.get_state(checks_key(repo, pr.number))
    )
    progress = review_progress(pr, assignees, load_checks(raw))
    owners = code_owner_report(await rules.of(pr.base_ref), pr)
    status = await approvals_of(service, repo, pr, owners, info=info, perms=perms)
    approval = approval_summary(status, progress)
    return {
        **progress.summary(),
        "approval": approval.model_dump(mode="json"),
        "completeness": completeness(progress, approval).model_dump(mode="json"),
    }


async def start_change(
    service: Service,
    login: str,
    repo: str,
    number: int | None,
    request: str,
    *,
    draft: bool = False,
    agent: str | None = None,
    thread_id: str | None = None,
    source: str = "dashboard",
) -> str:
    """Start an agent on a change to ``repo#number`` (or to ``repo``'s default branch
    when ``number`` is ``None``, to open a new PR or ``draft`` PR) that ``login``
    asked for in their own words (``playbooks/fix.py``): it edits a checkout, and the
    diff comes back as a ``pr.fix`` drafted for them, which only they push, as
    themselves. A conversation that asked (``thread_id``) is told when the diff is
    ready. Returns the request event's id, which the jobs API resolves to the job."""
    text, _ = redact_secrets(request.strip())
    event = Event(
        kind=EventKind.DASHBOARD_COMMAND,
        repo=repo,
        number=number,
        payload={
            "command": "fix",
            "by": login,
            "request": text,
            **({"draft": True} if draft else {}),
            **({"agent": agent} if agent else {}),
            **({"thread_id": thread_id} if thread_id else {}),
        },
        source=source,
    )
    await service.bus.publish(event)
    return event.id


async def _assignees(service: Service, repo: str, number: int) -> list[dict[str, Any]]:
    return [assignee_row(a) for a in await service.store.list_assignees(repo, number)]


async def _merge_queue(service: Service, repo: str) -> dict[str, Any]:
    """The repository's scheduled PRs in their merge order, and the first of them
    that is doing something (``domain/merge_schedule.py``)."""
    arms = ordered(await service.store.list_arms(repo))
    order = []
    head = None
    for a in arms:
        raw = await service.store.get_state(state_key(repo, a.number))
        state = ScheduleState.model_validate(raw) if isinstance(raw, dict) else None
        snap = await service.store.get_snapshot(repo, a.number)
        if head is None and state is not None and state.phase in ACTIVE:
            head = a.number
        order.append({"number": a.number, "title": snap.title if snap else ""})
    return {"head": head, "order": order}


def _chosen_jobs(asked: list[str], failing: set[str]) -> list[str]:
    """The failed jobs a person chose, by name; refused when one of them is not
    failing at the head (it passed meanwhile, or never ran)."""
    chosen = list(dict.fromkeys(j for j in asked if j))
    gone = [j for j in chosen if j not in failing]
    if gone:
        raise HTTPException(
            409, "not failing at this PR's head any more: " + ", ".join(gone)
        )
    return chosen


def _ci_summary(pr: PrSnapshot, profile: RepoProfile | None) -> dict[str, Any]:
    """``pr``'s CI as the merge schedule reads it (``domain/run_ci.py:ci_view``),
    and which of its checks belong to the newest runs."""
    view = ci_view(
        pr,
        profile.label_for("ci_gate") if profile else None,
        profile.ci.start if profile else None,
    )
    return {
        "state": view.state,
        "passed": view.passed,
        "running": view.running,
        "failed": [c.name for c in view.failed],
        "label": view.label,
        "latest": [c.id for c in latest_checks(pr.checks)],
    }


def service_of(request: Request) -> Service:
    return request.app.state.service


async def _can_push(service: Service, user: User, record: ActionRecord) -> bool | None:
    """Whether ``user`` may push to the branch of the PR ``record`` changes: they
    write to its repository, and for a fork, its author lets maintainers push. Only
    a hint for where the approval card sends a change; the push itself decides.
    A new PR without an open PR (``action.number is None``) never pushes straight to
    the default branch."""
    action = record.action
    if action.number is None:
        return False
    pr = await service.store.get_snapshot(action.repo, action.number)
    if pr is None:
        return None
    if not (await permission(service, user, action.repo)).at_least(Permission.WRITE):
        return False
    if pr.head_repo in (None, "", action.repo):
        return True
    return pr.maintainer_can_modify


async def _thread_context(
    service: Service,
    record: ActionRecord,
    snapshots: dict[tuple[str, int], PrSnapshot | None],
) -> dict[str, Any]:
    """Identifying context of the review comment a ``thread.reply`` targets.

    Reads the stored PR snapshot (cached per ``(repo, number)`` within a request) so
    existing proposals drafted without display metadata still show file, line, author,
    excerpt, and link; falls back to fields stored on the payload when the snapshot
    does not carry that thread.
    """
    action = record.action
    payload = action.payload
    raw_id = payload.get("comment_id")
    comment_id = (
        raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
    )
    path = payload.get("path") if isinstance(payload.get("path"), str) else None
    raw_line = payload.get("line")
    line = (
        raw_line
        if isinstance(raw_line, int) and not isinstance(raw_line, bool)
        else None
    )
    author = payload.get("author") if isinstance(payload.get("author"), str) else None
    excerpt = (
        payload.get("excerpt") if isinstance(payload.get("excerpt"), str) else None
    )
    url = payload.get("url") if isinstance(payload.get("url"), str) else None

    if action.number is not None and comment_id is not None:
        key = (action.repo, action.number)
        if key not in snapshots:
            snapshots[key] = await service.store.get_snapshot(
                action.repo, action.number
            )
        pr = snapshots[key]
        if pr is not None:
            match = find_thread_comment(pr, comment_id)
            if match is not None:
                thread, comment = match
                path = thread.path or path
                line = thread.line if thread.line is not None else line
                author = comment.author or author
                excerpt = comment_excerpt(comment.body) or excerpt
                url = comment_url(pr, comment.id) or url
            elif not url:
                url = comment_url(pr, comment_id) or None

    return {
        "comment_id": comment_id,
        "path": path or None,
        "line": line,
        "author": author or None,
        "excerpt": excerpt or None,
        "url": url or None,
    }


async def approvals_view(
    service: Service, repo: str, pr: PrSnapshot, owners: CodeOwnerReport
) -> dict[str, Any]:
    """``approvals_of`` as the dashboard shows it."""
    return (await approvals_of(service, repo, pr, owners)).model_dump(mode="json")


async def approvals_of(
    service: Service,
    repo: str,
    pr: PrSnapshot,
    owners: CodeOwnerReport,
    *,
    info: Any = None,
    perms: dict[str, Permission] | None = None,
) -> ApprovalStatus:
    """Where ``pr``'s reviews stand against its base branch's review rules, as GitHub
    counts them (``domain/approvals.py``): the rules are known for the default
    branch, and approvers' write access is read for each of them."""
    if info is None:
        info = await service.view_repo(repo)
    branch = info if info.default_branch == pr.base_ref else None
    approvers = {
        r.author
        for r in pr.reviews
        if r.state == ReviewEventState.APPROVED
        and r.author.lower() != pr.author.lower()
    }
    if perms is None and approvers:
        perms = await permissions_of(service, repo, list(approvers))
    writers = {
        login.lower()
        for login in approvers
        if (
            perms[login.lower()]
            if perms is not None and login.lower() in perms
            else await permission(service, User(login=login), repo)
        ).at_least(Permission.WRITE)
    }
    return approval_status(pr, branch, owners, writers)


async def _kept_permission(
    service: Service, user: User, repo: str
) -> tuple[Any, Permission | None, datetime | None]:
    """The user's record (a new one when the service has none), and the permission
    on ``repo`` it keeps, with when that was read."""
    from ..domain.ports import UserRecord

    record = await service.store.get_user(user.login) or UserRecord(
        login=user.login, name=user.name, avatar_url=user.avatar_url
    )
    kept = Permission(record.permissions[repo]) if repo in record.permissions else None
    return record, kept, record.permissions_checked.get(repo)


_SAVES: dict[str, asyncio.Lock] = {}
"""One lock per person (lowercase login) for keeping a permission read on their
record."""


def _read_permission(
    service: Service, user: User, repo: str, record: Any, *, live: bool = False
) -> asyncio.Future[Permission]:
    """The read of the user's permission on ``repo`` from the forge, kept on their
    record once it answers: the one under way, or a new one. ``live=True`` (used on
    explicit refusal rechecks) bypasses the forge reader's short TTL cache."""
    key = (repo, user.login.lower())
    reading = service._permission_reads.get(key)
    if reading is None:

        async def _load() -> Permission:
            reader = service.a.actuator_reader if live else service.a.forge
            perm = await reader.get_permission(repo, user.login)
            # Reads for several repositories end at once: each saves onto the
            # newest record, or one would drop what another just kept.
            async with _SAVES.setdefault(user.login.lower(), asyncio.Lock()):
                latest = await service.store.get_user(user.login) or record
                latest.permissions[repo] = perm.value
                latest.permissions_checked[repo] = service.clock.now()
                await service.store.save_user(latest)
            return perm

        reading = asyncio.ensure_future(_load())
        service._permission_reads[key] = reading
        reading.add_done_callback(lambda _: service._permission_reads.pop(key, None))
        # Read: a refresh nobody waits for may fail, and the next view tries again.
        reading.add_done_callback(lambda f: f.cancelled() or f.exception())
    return reading


async def _permission_with_record(
    service: Service,
    user: User,
    repo: str,
    record: Any,
    *,
    recheck: bool = False,
) -> Permission:
    now = service.clock.now()
    kept = Permission(record.permissions[repo]) if repo in record.permissions else None
    checked = record.permissions_checked.get(repo)
    fresh_for = REFUSAL_RECHECK if recheck else PERMISSION_REFRESH
    if kept is not None and checked and now - checked < fresh_for:
        return kept
    reading = _read_permission(service, user, repo, record, live=recheck)
    if recheck and kept is not None:
        try:
            return await asyncio.shield(reading)
        except Exception:  # the forge did not answer: the kept refusal stands
            return kept
    if kept is not None and checked and now - checked < PERMISSION_TTL:
        return kept
    return await asyncio.shield(reading)


async def permission(
    service: Service, user: User, repo: str, *, recheck: bool = False
) -> Permission:
    """The user's permission on ``repo``, cached for at most ``PERMISSION_TTL`` per
    repository, for viewing only; one older than ``PERMISSION_REFRESH`` is still
    shown at once while it is read again in the background. With ``recheck`` (before
    a refusal is shown) one older than ``REFUSAL_RECHECK`` is read again and waited
    for, so someone given access on the forge has it on their next load; when that
    read fails, the kept one stands."""
    record, _, _ = await _kept_permission(service, user, repo)
    return await _permission_with_record(service, user, repo, record, recheck=recheck)


async def recheck_later(service: Service, user: User, repo: str) -> bool:
    """Read the user's permission on ``repo`` again in the background unless it was
    read in the last ``REFUSAL_RECHECK``; whether a read is under way."""
    record, kept, checked = await _kept_permission(service, user, repo)
    if kept is not None and checked and service.clock.now() - checked < REFUSAL_RECHECK:
        return (repo, user.login.lower()) in service._permission_reads
    _read_permission(service, user, repo, record, live=True)
    return True


def rechecking(service: Service, user: User) -> bool:
    """Whether a read of the user's permission is under way."""
    login = user.login.lower()
    return any(who == login for _, who in service._permission_reads)


async def permissions_of(
    service: Service, repo: str, logins: list[str]
) -> dict[str, Permission]:
    """Each login's cached permission on ``repo`` (by lowercase login), batch-loading
    stored user records in one query and reading expired ones in parallel."""
    from ..domain.ports import UserRecord

    by_lower: dict[str, str] = {}
    for login in logins:
        by_lower.setdefault(login.lower(), login)
    if not by_lower:
        return {}
    stored = await service.store.get_users_many(list(by_lower.values()))
    stored_lower = {k.lower(): v for k, v in stored.items()}

    async def _one(login: str) -> Permission:
        rec = (
            stored.get(login)
            or stored_lower.get(login.lower())
            or UserRecord(login=login)
        )
        return await _permission_with_record(service, User(login=login), repo, rec)

    resolved = await asyncio.gather(*(_one(login) for login in by_lower.values()))
    return dict(zip(by_lower.keys(), resolved, strict=True))


async def may_view(
    service: Service, user: User, repo: str, *, recheck: bool = True
) -> bool:
    """Whether ``user`` may use the dashboard for ``repo`` (design 2.3): write access
    on GitHub, or a place in its People record with access to it, unless
    ``config/access.yaml`` blocks them (design 2.7). With ``recheck``, a refusal reads
    their permission again first (``permission(recheck=True)``)."""
    if service.access.blocked(user.login, repo):
        return False

    async def allowed(perm: Permission) -> bool:
        if perm.at_least(Permission.WRITE):
            return True
        return perm.at_least(Permission.READ) and (
            user.login.lower() in await service.governance.members_of(repo)
        )

    if await allowed(await permission(service, user, repo)):
        return True
    return recheck and await allowed(
        await permission(service, user, repo, recheck=True)
    )


async def require_view(service: Service, user: User, repo: str) -> None:
    check_repo(repo)
    if not await may_view(service, user, repo):
        raise HTTPException(
            403,
            f"you need write access to {repo}, or a place in its People record, "
            "to see it here",
        )


async def visible_repos(
    service: Service, user: User, *, recheck: bool = False
) -> list[str]:
    """The repositories ``user`` may see here, by their kept permissions. With
    ``recheck`` (a page loading), each refusal is read again: waited for when they
    would see none, else in the background for ``rechecking`` to report, so a page
    never waits on the forge for a person who already sees something."""
    records = await service.store.list_repos()
    if not records:
        return []
    repos = [record.repo for record in records]
    allowed = await asyncio.gather(
        *(may_view(service, user, repo, recheck=False) for repo in repos)
    )
    shown = {repo for repo, ok in zip(repos, allowed, strict=True) if ok}
    refused = [
        repo
        for repo in repos
        if repo not in shown and not service.access.blocked(user.login, repo)
    ]
    if recheck and refused and not shown:
        again = await asyncio.gather(*(may_view(service, user, r) for r in refused))
        shown |= {repo for repo, ok in zip(refused, again, strict=True) if ok}
    elif recheck:
        for repo in refused:
            await recheck_later(service, user, repo)
    return [repo for repo in repos if repo in shown]


def _repo(repo: str) -> str:
    """The repository a route names, canonical; 404 when it names none here."""
    try:
        return check_repo(repo)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


repo_param = _repo


class OverrideBody(BaseModel):
    scores: dict[str, float] | None = None
    manual_boost: float | None = None
    tier: str | None = None
    reason: str


class ApproveBody(BaseModel):
    payload: dict[str, Any] | None = None
    as_me: bool = Field(
        default=False,
        description=(
            "Act with the approver's own GitHub account. Required (true) for pr.fix, "
            "pr.approve, pr.edit, issue.edit, ci.approve_run, thread.resolve; optional "
            "for review.post/issue.comment; MUST be false/omitted for code.update and "
            "other service-executed actions."
        ),
    )
    post_language: Literal["repo", "en", "zh"] | None = None
    """Optional posting language override: ``repo`` (repository public language),
    ``en``, or ``zh``. Translates the text before posting if needed."""


class RejectBody(BaseModel):
    reason: str = ""


class EditBody(BaseModel):
    payload: dict[str, Any]


class FilterFindingsBody(BaseModel):
    keep_ids: list[str]


class RepoBody(BaseModel):
    repo: str


class HashBody(BaseModel):
    hash: str


class SettingsBody(BaseModel):
    layer: dict[str, Any] | None = None
    yaml: str | None = None
    title: str = "profile: update settings"


class LabBody(BaseModel):
    lab: str | None = None
    template: str
    args: dict[str, str] = Field(default_factory=dict)


class PauseBody(BaseModel):
    reason: str = ""


class ApprovePrBody(BaseModel):
    body: str = Field(default="", max_length=20_000)
    head: str | None = None
    """The head the person looked at; a newer one refuses the approval."""


class AssignBody(BaseModel):
    logins: list[str] = Field(min_length=1, max_length=10)
    role: PrRole = "reviewer"
    request_review: bool = True
    """For reviewers, also request their review on GitHub, under the repository's
    rule; owners are never asked to review by it."""


class ClaimBody(BaseModel):
    role: PrRole = "reviewer"


class CommentCheckBody(BaseModel):
    thread_ids: list[str] = Field(default_factory=list, max_length=500)
    """Only these review threads, checked again even at the same head; empty: every
    open one not checked at the head."""


class ResolveThreadsBody(BaseModel):
    thread_ids: list[str] = Field(min_length=1, max_length=500)


class AnswerBody(BaseModel):
    allow: bool = True
    option_id: str | None = None
    answers: dict[str, list[str]] = Field(default_factory=dict)
    message: str = Field(default="", max_length=4000)


async def is_maintainer(service: Service, user: User, repo: str) -> bool:
    """Whether ``user`` maintains ``repo`` (``ConfigGate``: its People record's
    maintainers, else its GitHub admins), checked live."""
    profile = await service.profiles.active(repo)
    decision = await service.gate.check(repo, user.login, profile, person=True)
    return decision.allowed


async def shows_maintainer(service: Service, user: User, repo: str) -> bool:
    """Whether a view shows ``user`` the controls of ``repo``'s maintainers:
    ``is_maintainer``, kept ``VIEW_CHECK_SECONDS`` (``Service.view_cached``), since
    pages that reload often would otherwise read the person's permission from the
    forge each time. What they then change goes through the gate, live."""
    return bool(
        await service.view_cached(
            ("maintainer", repo, user.login.lower()),
            lambda: is_maintainer(service, user, repo),
            seconds=VIEW_CHECK_SECONDS,
        )
    )


VIEW_CHECK_SECONDS = 60.0
"""How long a page shows a kept check of who maintains or owns: a change in the memory
repo or of the owner drops it at once; one on the forge shows within this."""


async def shows_gate(
    service: Service, user: User, repo: str, profile: RepoProfile | None
) -> GateDecision:
    """``ConfigGate.check`` for ``user`` on ``repo``, kept for the views like
    ``shows_maintainer``: what a page shows about who may configure it. A change
    itself goes through the gate, live."""
    return await service.view_cached(
        ("gate", repo, user.login.lower()),
        lambda: service.gate.check(repo, user.login, profile, person=True),
        seconds=VIEW_CHECK_SECONDS,
    )


async def shows_owner(service: Service, login: str) -> GateDecision:
    """``Service.service_gate`` for ``login``, kept for the views: who sees what the
    service's owner sees (everyone's usage, the service's log). What the owner then
    changes goes through the gate, live."""
    return await service.view_cached(
        ("service_gate", login.lower()),
        lambda: service.service_gate(login),
        seconds=VIEW_CHECK_SECONDS,
    )


CONNECTION_FIELDS = frozenset(
    {"host", "user", "port", "proxy_jump", "identity_file", "ssh_config"}
)
"""How the service reaches a test machine: shown only to who ``sees_internals``."""


async def sees_internals(service: Service, user: User) -> bool:
    """Whether ``user`` sees how the service is reached and run: the raw settings
    file, the test machines' connections, the model APIs' addresses. Its owner,
    service admins, operators, and anyone holding ``Grant.SEE_INTERNALS`` in a
    repository do; other members see what they need to use it, such as each
    machine's name, description, and what it is for."""
    if user.login.lower() in {o.lower() for o in service.settings.operators}:
        return True
    if (await shows_owner(service, user.login)).allowed:
        return True
    if service.access.is_admin(user.login):
        return True
    for repo in await visible_repos(service, user):
        if (await access_of(service, user, repo)).can(Grant.SEE_INTERNALS):
            return True
    return False


async def access_of(
    service: Service, user: User, repo: str, *, recheck: bool = False
) -> Effective:
    """``user``'s role and permissions in ``repo`` (``Service.access_for``, design
    2.7), with their permission read as the views read it (``recheck``: read again,
    before a refusal)."""
    return await service.access_for(
        user.login, repo, await permission(service, user, repo, recheck=recheck)
    )


async def require_grant(
    service: Service, user: User, repo: str, grant: Grant, doing: str
) -> Effective:
    """403 unless ``user`` holds ``grant`` in ``repo``; ``doing`` names what they
    tried, for the message. Someone with no role there has their permission read
    again first."""
    effective = await access_of(service, user, repo)
    if effective.role is None:  # no access at all: read their permission again
        effective = await access_of(service, user, repo, recheck=True)
    if not effective.can(grant):
        why = effective.withheld.get(grant)
        role = (
            ROLE_NAMES.get(effective.role, "no role") if effective.role else "no role"
        )
        raise HTTPException(
            403,
            f"your role in {repo} ({role}) does not let you {doing}"
            + (f": {why}" if why else "")
            + "; the service's owner or a service admin can change that",
        )
    return effective


async def require_propose(service: Service, user: User, repo: str) -> None:
    """403 unless ``user`` may change ``repo``'s settings: its maintainers apply
    them (the configuration gate decides that, live); anyone else proposes them to
    the maintainers, when their role lets them (``Grant.PROPOSE``)."""
    if await shows_maintainer(service, user, repo):
        return
    await require_grant(
        service, user, repo, Grant.PROPOSE, "propose changes to its settings"
    )


async def takes_part(service: Service, login: str, repo: str, number: int) -> bool:
    """Whether ``login`` reviews or owns ``repo#number`` here (``PrAssignee``)."""
    me = login.lower()
    return any(
        a.login.lower() == me for a in await service.store.list_assignees(repo, number)
    )


async def review_refusal(
    service: Service, user: User, repo: str, number: int
) -> str | None:
    """Why ``user`` may not have agents review or follow up ``repo#number``
    (``Grant.REVIEW_ANY``, or ``REVIEW_ASSIGNED`` on a PR they review or own), or
    ``None`` when they may."""
    effective = await access_of(service, user, repo)
    if effective.can(Grant.REVIEW_ANY):
        return None
    role = ROLE_NAMES[effective.role] if effective.role else "no role"
    if effective.can(Grant.REVIEW_ASSIGNED):
        if await takes_part(service, user.login, repo, number):
            return None
        return (
            f"your role in {repo} ({role}) lets you have agents review only the PRs "
            "you review or own"
        )
    return f"your role in {repo} ({role}) does not let you have agents review PRs"


async def require_review(service: Service, user: User, repo: str, number: int) -> None:
    why = await review_refusal(service, user, repo, number)
    if why:
        raise HTTPException(403, why)


async def machine_refusal(
    service: Service,
    user: User,
    repo: str,
    name: str,
    pr: PrSnapshot | None = None,
) -> str | None:
    """Why ``user`` may not have work on ``repo`` (its PR ``pr``) run on test machine
    ``name``, or ``None``: their own machine needs ``Grant.OWN_MACHINES``; the
    service's needs ``USE_MACHINES``, a place in ``Limits.machines`` when they are
    limited, and for a PR from outside the team, ``MACHINES_OUTSIDE_PRS``."""
    machine = service.machines.get(name)
    if machine is None:
        return None
    effective = await access_of(service, user, repo)
    role = ROLE_NAMES[effective.role] if effective.role else "no role"
    if owns(machine, user.login):
        if effective.can(Grant.OWN_MACHINES):
            return None
        return f"your role in {repo} ({role}) does not let you use your own machines"
    if not effective.can(Grant.USE_MACHINES):
        return (
            f"your role in {repo} ({role}) does not let you use the service's test "
            "machines; add your own under My machines"
        )
    if effective.limits.machines is not None and name not in effective.limits.machines:
        return f"{name} is not among the test machines you may use"
    if pr is not None and not effective.can(Grant.MACHINES_OUTSIDE_PRS):
        profile = await service.profiles.active(repo)
        if profile is not None and not await author_is_team(
            service.a.forge, profile, pr
        ):
            return (
                f"#{pr.number} comes from outside the team, and your role in {repo} "
                f"({role}) does not let you run outside contributors' code on the "
                "service's test machines"
            )
    return None


TIMELINE_PAYLOAD = [
    "result.findings",
    "result.new_findings",
    "result.statuses",
    "comments",
]
"""What of an action's payload the PR page reads (``timeline_row``, its reviews'
inline comments)."""
QUALITY_PAYLOAD = ["kind", "result.quality"]
"""What of a review's payload its quality needs (``domain/review.py:review_quality``)."""


def fixable_findings(result: Any) -> int:
    """How many findings a review's result leaves to fix: its findings, a
    follow-up's new ones, and the earlier ones it did not find resolved."""
    if not isinstance(result, dict):
        return 0
    statuses = result.get("statuses") or []
    return (
        len(result.get("findings") or [])
        + len(result.get("new_findings") or [])
        + sum(
            1 for s in statuses if isinstance(s, dict) and s.get("status") != "resolved"
        )
    )


def timeline_row(record: ActionRecord, proposal: Proposal | None) -> dict[str, Any]:
    """An action as the PR page's timeline shows it: everything but its payload,
    which holds review drafts, inline comments, and patches (one PR's records ran to
    1.4 MB, sent again on every reload). A review keeps how many findings it leaves
    to fix (``fixable``), which the Fix button needs."""
    row = record.model_dump(mode="json", exclude={"action": {"payload"}})
    payload: dict[str, Any] = {}
    if record.action.kind == ActionKind.REVIEW_POST:
        result = record.action.payload.get("result")
        if isinstance(result, dict) and any(v is not None for v in result.values()):
            payload["fixable"] = fixable_findings(result)
    row["action"]["payload"] = payload
    row["proposal"] = proposal.model_dump(mode="json") if proposal else None
    return row


def proposal_requester(proposal: Proposal, record: ActionRecord | None) -> str | None:
    """Who asked for a proposal's action: the reviewer a draft is for, or the person
    whose request on the dashboard or in chat produced it; None for the service's
    own work."""
    if proposal.requested_by:
        return proposal.requested_by
    return record.action.provenance.requested_by if record else None


def waits_on(proposal: Proposal, record: ActionRecord | None, login: str) -> bool:
    """Whether ``proposal`` waits on ``login``, among the people who may decide it:
    they asked for it (or it is drafted for them), or nobody in particular did (the
    service's own work, for its maintainers), or it changes the service's code (for
    its owner). The waiting count and Home's feed show only these; the Approvals page
    lists every proposal its viewer may decide or see."""
    if record is not None and record.action.kind == ActionKind.CODE_UPDATE:
        return True
    requester = proposal_requester(proposal, record)
    return not requester or requester.lower() == login.lower()


async def may_decide(
    service: Service,
    user: User,
    proposal: Proposal,
    record: ActionRecord | None,
    *,
    maintainer: bool | None = None,
) -> bool:
    """Whether ``user`` approves, edits, or rejects ``proposal`` (design 2.7):
    anyone holding ``Grant.DECIDE_OTHERS`` in its repository decides every proposal,
    and a reviewer decides the ones they asked for; changes to ``code_repo`` need
    the service's owner."""
    if record is not None and record.action.kind == ActionKind.CODE_UPDATE:
        allowed, _ = await code_maintainer(service, user)
        return allowed
    requester = proposal_requester(proposal, record)
    if requester and requester.lower() == user.login.lower():
        return True
    if maintainer is None:
        maintainer = (await access_of(service, user, proposal.repo)).can(
            Grant.DECIDE_OTHERS
        )
    return maintainer


async def owns_pr(service: Service, login: str, repo: str, number: int | None) -> bool:
    """Whether ``login`` is one of the owners of ``repo#number`` here (``PrAssignee``
    with the ``owner`` role): who answers for the PR's progress."""
    if number is None:
        return False
    me = login.lower()
    return any(
        a.role == "owner" and a.login.lower() == me
        for a in await service.store.list_assignees(repo, number)
    )


async def may_edit(
    service: Service,
    user: User,
    proposal: Proposal,
    record: ActionRecord | None,
    *,
    maintainer: bool | None = None,
) -> bool:
    """Whether ``user`` changes ``proposal``'s draft, by hand or in the conversation
    about the work that made it: whoever decides it (``may_decide``), and the owners
    of the PR it is for, who change others' work on their PR. Deciding it stays with
    the person who asked for it and the repository's maintainers."""
    if await may_decide(service, user, proposal, record, maintainer=maintainer):
        return True
    if record is None or record.action.kind == ActionKind.CODE_UPDATE:
        return False
    return await owns_pr(service, user.login, proposal.repo, record.action.number)


async def require_edit(service: Service, user: User, proposal: Proposal) -> None:
    record = await service.store.get_action(proposal.action_id)
    if record is not None and record.action.kind == ActionKind.CODE_UPDATE:
        await require_decide(service, user, proposal)
        return
    await require_view(service, user, proposal.repo)
    if not await may_edit(service, user, proposal, record):
        raise HTTPException(
            403,
            f"a maintainer of {proposal.repo}, the person who asked for it, or the "
            "PR's owner changes this",
        )


async def require_decide(service: Service, user: User, proposal: Proposal) -> None:
    record = await service.store.get_action(proposal.action_id)
    if record is not None and record.action.kind == ActionKind.CODE_UPDATE:
        allowed, reason = await code_maintainer(service, user)
        if not allowed:
            raise HTTPException(403, reason)
        return
    await require_view(service, user, proposal.repo)
    if not await may_decide(service, user, proposal, record):
        raise HTTPException(
            403,
            f"a maintainer of {proposal.repo} decides this; you did not ask for it",
        )


async def may_answer(service: Service, user: User, question: AgentQuestion) -> bool:
    """Who answers an agent's question: the person who asked for its work, if they
    may see the repository, or anyone holding ``Grant.DECIDE_OTHERS`` there;
    operators answer for work outside a repository."""
    if question.repo is None:
        return user.login in service.settings.operators
    if not await may_view(service, user, question.repo):
        return False
    if question.asked_for and question.asked_for.lower() == user.login.lower():
        return True
    return (await access_of(service, user, question.repo)).can(Grant.DECIDE_OTHERS)


def addressed_to(question: AgentQuestion, login: str) -> bool:
    """Whether ``question`` waits on ``login``: it is for them (``asked_for``) or for
    nobody in particular. The waiting counts and Home's feed show only these; other
    people's questions stay answerable on the Questions page by whoever ``may_answer``."""
    return not question.asked_for or question.asked_for.lower() == login.lower()


class DeployBody(BaseModel):
    sha: str = Field(min_length=7, max_length=40, pattern=r"^[0-9a-f]+$")


async def code_maintainer(service: Service, user: User) -> tuple[bool, str]:
    """Whether ``user`` may approve changes to the service's own code (start a
    self-improvement, merge, deploy), and why not: only its owner (design 5.12)."""
    decision = await service.service_gate(user.login)
    return decision.allowed, "" if decision.allowed else decision.reason


class PrTarget(BaseModel):
    repo: str
    number: int


class LevelBody(BaseModel):
    level: Autonomy
    conditions: Conditions | None = None
    otherwise: Autonomy | None = None


class AutomationBody(BaseModel):
    trigger: Literal["manual", "scan", "events"]
    every_hours: int = Field(default=6, ge=1, le=168)
    max_prs: int = Field(default=5, ge=1, le=50)
    followups: bool = True


class ReviewGuidesBody(BaseModel):
    writing_guide: str | None = Field(default=None, max_length=8000)
    quality_guide: str | None = Field(default=None, max_length=8000)
    """Empty, or the service's default, restores the default."""
    quick_quality: bool = True
    suggest_ci_gate: bool | None = None
    """Whether a ready first review suggests the ``ci_gate`` label; None leaves it as it is."""
    followup_mode: Literal["auto", "blind_full", "delta"] | None = None
    """How follow-up reviews audit new pushes: ``auto`` (default: focused delta for
    small pushes, blind full review for large ones), ``blind_full``, or ``delta``;
    omitted leaves it as it is."""
    reproduce_mode: Literal["propose", "auto", "manual"] | None = None
    """How review-triggered reproductions (``lab --reproduce``) run: ``propose``
    (default), ``auto``, or ``manual``; omitted leaves it as it is."""
    reproduce_guide: str | None = Field(default=None, max_length=8000)
    """Natural-language guidance on which PRs warrant a full reproduction; empty removes it."""
    reproduce_min_score: int | None = Field(default=None, ge=0, le=100)
    """Minimum review quality score (0-100) required before automatic review
    reproductions run; omitted leaves it as it is, explicit null clears it."""
    skill: str | None = Field(default=None, max_length=300)
    """The review skill (``review.skill``); None leaves it as it is."""
    instructions: str | None = Field(default=None, max_length=8000)
    """The maintainers' review instructions; None leaves them, empty removes them."""


def cron_every(hours: int) -> str:
    """A cron schedule (UTC) for every ``hours`` hours; daily and weekly at 02:00."""
    if hours >= 168:
        return "0 2 * * 1"
    if hours >= 24:
        return "0 2 * * *"
    return f"0 */{hours} * * *" if hours > 1 else "0 * * * *"


def hours_of(cron: str) -> int | None:
    """The interval ``cron_every`` would turn into ``cron``, if it is one of those."""
    if cron == "0 2 * * 1":
        return 168
    if cron == "0 2 * * *":
        return 24
    if cron == "0 * * * *":
        return 1
    m = re.fullmatch(r"0 \*/(\d+) \* \* \*", cron)
    return int(m.group(1)) if m else None


class ReviewsBody(BaseModel):
    prs: list[PrTarget]
    agent: str | None = None
    """The runtime to review with; empty follows each repository's route."""
    reproduce: bool = False
    """Single-run override allowing automatic background reproduction for these reviews."""
    fresh: bool = False
    """Start a new review for the requester even when someone else is already
    reviewing or drafted this commit with the same agent (or it was already
    reviewed at this head)."""


class ReviewBody(BaseModel):
    agent: str | None = None
    full: bool = False
    """Review the whole PR again, not only what changed since its last review."""
    reproduce: bool = False
    """Single-run override allowing automatic background reproduction for this review."""
    fresh: bool = False
    """Start a new review for the requester even when someone else is already
    reviewing or drafted this commit with the same agent (or it was already
    reviewed at this head)."""


MAX_EVALUATIONS = 500
"""PRs one request may re-score; each runs an agent."""


class EvaluationsBody(BaseModel):
    prs: list[PrTarget]


class QualityBody(EvaluationsBody):
    quick: bool = False
    """Score quickly from the diff even a PR that has a review."""


class RefreshBody(BaseModel):
    repos: list[str] = Field(default_factory=list)
    """Repositories to read now; empty means every one the user sees."""


class MergePrBody(BaseModel):
    method: Literal["squash", "merge", "rebase"]
    subject: str = Field(default="", max_length=256)
    body: str = Field(default="", max_length=65_536)
    head: str = Field(min_length=7, max_length=64)
    """The head the person looked at; a newer one refuses the merge."""


class EditPrBody(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    body: str = Field(default="", max_length=65_536)


class MergeBaseBody(BaseModel):
    agent: str | None = None
    """The agent that resolves conflicts, when there are any."""


class ServiceFixCiBody(BaseModel):
    jobs: list[str] = Field(default_factory=list, max_length=200)
    """The failed jobs to fix, by name; empty for every one."""
    agent: str | None = None
    note: str = Field(default="", max_length=2000)


class CiJobsBody(BaseModel):
    jobs: list[str] = Field(default_factory=list, max_length=200)
    """The failed jobs to act on, by name; empty for every one."""


class FixCiBody(BaseModel):
    jobs: list[str] = Field(default_factory=list, max_length=200)
    """The failed jobs to fix, by name; empty for every one."""
    agent: str | None = None
    lab: str | None = None
    """A test machine to test the fix on; none tests nothing."""
    gpu: bool = False
    """Whether the tests need a GPU: the session leases an idle one."""
    note: str = Field(default="", max_length=2000)


class BranchFixCiBody(FixCiBody):
    draft: bool = False
    """Whether to open the resulting fix PR as a draft PR."""


class FixBody(BaseModel):
    review: str | None = None
    """The review action whose findings to fix; the PR's latest review by default."""
    findings: list[str] = Field(default_factory=list)
    """Finding ids to fix; all of them when empty."""
    agent: str | None = None
    note: str = Field(default="", max_length=2000)
    request: str = Field(default="", max_length=8000)
    """A change in the person's own words, instead of a review's findings."""


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.get("/forges")
    async def forges_view(user: User = Depends(current_user)) -> dict[str, Any]:
        """The forges this service serves, the default first: how the dashboard names
        their repositories and people, and links to them."""
        return {
            "default": default_forge(),
            "forges": [dataclasses.asdict(i) for i in all_infos()],
        }

    @r.get("/me")
    async def me(
        request: Request, recheck: bool = False, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Who is signed in and what they see. A page asks with ``recheck`` when it
        loads, so a repository they were just given shows (``visible_repos``);
        ``rechecking`` says a read is still under way and the page asks again."""
        service = service_of(request)
        repos = await visible_repos(service, user, recheck=recheck)
        from .translate import load_user_language_prefs

        lang_prefs = await load_user_language_prefs(service.store, user.login)
        return {
            **user.model_dump(),
            "operator": user.login in service.settings.operators,
            "repos": repos,
            "rechecking": rechecking(service, user),
            "dev_mode": service.settings.dev_mode,
            "standby": service.settings.standby,
            "paused": bool(await service.store.get_state("paused")),
            "can_post_as_me": await service.can_post_as(user.login),
            "can_see_feishu": await can_see_feishu(service, user),
            "language_prefs": lang_prefs.model_dump(mode="json"),
            "pending_questions": len(
                [
                    q
                    for q in await service.store.list_questions(QuestionState.PENDING)
                    if addressed_to(q, user.login)
                    and await may_answer(service, user, q)
                ]
            ),
        }

    # -- repositories and profiles ------------------------------------------------------

    @r.get("/repos")
    async def repos(request: Request, user: User = Depends(current_user)) -> Response:
        service = service_of(request)
        visible = set(await visible_repos(service, user))
        key = ("repos", user.login.lower(), tuple(sorted(visible)))

        async def compute() -> list[dict[str, Any]]:
            records, snap_counts, prop_counts = await asyncio.gather(
                service.store.list_repos(),
                service.store.count_open_snapshots_by_repo(),
                service.store.count_pending_proposals_by_repo(),
            )
            shown = [record for record in records if record.repo in visible]
            states = await asyncio.gather(
                *(service.store.get_profile_state(rec.repo) for rec in shown)
            )
            return [
                {
                    **record.model_dump(mode="json"),
                    "open_prs": snap_counts.get(record.repo, 0),
                    "pending_proposals": prop_counts.get(record.repo, 0),
                    "candidate_pending": bool(state and state.candidate_hash),
                    "candidate_error": state.candidate_error if state else None,
                }
                for record, state in zip(shown, states, strict=True)
            ]

        return await request.app.state.recent.json(key, compute)

    @r.post("/repos")
    async def add_repo(
        request: Request, body: RepoBody, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(body.repo)
        decision = await service.gate.check(
            repo, user.login, await service.profiles.active(repo), person=True
        )
        if not decision.allowed:
            raise HTTPException(403, decision.reason)
        try:
            record = await service.add_repo(repo, user.login)
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return record.model_dump(mode="json")

    @r.get("/repos/{repo:path}/profile")
    async def get_profile(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        lock = await service.profiles.lock(repo)
        # The candidate and its layers read the repository's own profile file from
        # the forge: kept a minute for the page, dropped by any change to the memory
        # repo or the profile (``Service.forget_views``); approving checks live.
        state = await service.view_cached(
            ("profile", repo, "state"),
            lambda: service.profiles.refresh(repo),
            seconds=60,
        )
        layers = await service.view_cached(
            ("profile", repo, "layers"),
            lambda: service.loader.layers(repo),
            seconds=60,
        )
        current = await service.profiles.active(repo)
        can = await shows_gate(service, user, repo, current)
        return {
            "lock": lock.model_dump(mode="json", by_alias=True) if lock else None,
            "candidate": state.model_dump(mode="json"),
            "layers": [
                {
                    "name": layer.name,
                    "kind": layer.kind,
                    "source": layer.source,
                    "hash": layer.hash,
                }
                for layer in layers
            ],
            "memory_layer": (
                await service.a.memory.read_text(f"{repo_dir(repo)}/profile.yaml")
            )
            or "",
            "can_configure": can.allowed,
            "gate": can.model_dump(mode="json"),
        }

    @r.get("/repos/{repo:path}/pr-activity")
    async def repo_pr_activity(
        request: Request,
        repo: str,
        days: int = Query(default=30, ge=7, le=90),
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Daily PR opened, merged, and open-backlog counts for ``repo`` over the
        last ``days`` UTC days (cached 10 minutes per repository)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        now = service.clock.now()
        since = now - timedelta(days=90)

        async def read_timeline() -> list[PrTimelineEntry]:
            try:
                return await service.a.forge.list_pr_timeline(repo, since)
            except Exception:
                return []

        forge_entries = await service.view_cached(
            ("pr_activity", repo), read_timeline, seconds=600
        )
        snaps = await service.store.list_snapshots(repo)
        local_entries = [
            PrTimelineEntry(
                number=p.number,
                state=p.state,
                created_at=p.created_at,
                merged_at=p.updated_at if p.state == PrState.MERGED else None,
                closed_at=p.updated_at if p.state == PrState.CLOSED else None,
                updated_at=p.updated_at,
            )
            for p in snaps
        ]
        # Forge entries win over local snapshots (they carry exact mergedAt/closedAt).
        combined = [*local_entries, *forge_entries]
        open_now = (
            sum(1 for p in snaps if p.state == PrState.OPEN)
            if snaps
            else sum(1 for e in forge_entries if e.state == PrState.OPEN)
        )
        series = build_pr_activity(
            repo, combined, now=now, days=days, current_open=open_now
        )
        return series.model_dump(mode="json")

    @r.get("/repos/{repo:path}/issue-activity")
    async def repo_issue_activity(
        request: Request,
        repo: str,
        days: int = Query(default=30, ge=7, le=90),
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Daily issue opened, closed, and open-backlog counts for ``repo`` over
        the last ``days`` UTC days (cached 10 minutes per repository)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        now = service.clock.now()
        since = now - timedelta(days=90)

        async def read_issues() -> tuple[list[IssueTimelineEntry], int | None]:
            try:
                return await service.a.forge.list_issue_timeline(repo, since)
            except Exception:
                return [], None

        entries, open_total = await service.view_cached(
            ("issue_activity", repo), read_issues, seconds=600
        )
        series = build_issue_activity(
            repo, entries, now=now, days=days, current_open=open_total
        )
        return series.model_dump(mode="json")

    @r.get("/repos/{repo:path}/star-history")
    async def repo_star_history(
        request: Request,
        repo: str,
        days: int | None = Query(default=None, ge=7, le=90),
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Star history curve for ``repo``: all-time cumulative when ``days`` is
        omitted, or daily new & cumulative stars over the last ``days`` UTC days
        (cached 30 minutes per repository)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        now = service.clock.now()
        since = now - timedelta(days=90)

        async def read_stars() -> StarHistoryRaw:
            try:
                return await service.a.forge.get_star_history(repo, since)
            except Exception:
                return StarHistoryRaw()

        raw = await service.view_cached(
            ("star_history", repo), read_stars, seconds=1800
        )
        series = build_star_history(repo, raw, now=now, days=days)
        return series.model_dump(mode="json")

    @r.post("/repos/{repo:path}/profile/approve")
    async def approve_profile(
        request: Request,
        repo: str,
        body: HashBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        try:
            decision, change = await service.profiles.approve_candidate(
                repo, user.login, body.hash
            )
        except ProfileError as e:
            raise HTTPException(409, str(e)) from e
        if change is None:
            raise HTTPException(403, decision.reason)
        pending = await service.open_lock_change(repo, body.hash)
        if pending is not None:
            # A retry after a failed write: approve the change already staged.
            change = pending
            _, status = await _merge_memory(
                service.approve_memory_change(change.id, user.login)
            )
        else:
            await service.store.save_memory_change(change)
            record = await service.pipeline.submit(
                make_action(
                    ActionKind.MEMORY_CHANGE,
                    repo,
                    MemoryChangePayload(change_id=change.id),
                    discriminator=change.id,
                )
            )
            await service.store.add_audit(
                AuditEntry(
                    kind="config",
                    repo=repo,
                    actor=user.login,
                    summary=f"approved profile {body.hash}",
                )
            )
            await service.actuator.drain()
            done = await service.store.get_action(record.action.id) or record
            if done.status == ActionStatus.FAILED:
                raise HTTPException(
                    502, _memory_write_failed(done.error or "unknown error")
                )
            status = str(done.status)
        stored = await service.store.get_memory_change(change.id)
        if stored and stored.state == MemoryChangeState.CONFLICT:
            raise HTTPException(
                409,
                "The approval is recorded, but the change conflicts with the memory "
                f"repo: {redact_secrets(stored.rejected_reason or '')[0]}",
            )
        return {
            "change": stored.model_dump(mode="json") if stored else None,
            "action": status,
        }

    @r.put("/repos/{repo:path}/settings")
    async def put_settings(
        request: Request,
        repo: str,
        body: SettingsBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_propose(service, user, repo)
        try:
            layer = (
                body.layer
                if body.layer is not None
                else parse_yaml(body.yaml or "", "settings")
            )
            merged, change = await service.profiles.propose_memory_layer(
                repo, layer, user.login, body.title
            )
        except ProfileError as e:
            raise HTTPException(422, str(e)) from e
        current = await service.profiles.active(repo)
        decision = await service.gate.check(
            repo, user.login, current, merged.profile, person=True
        )
        if decision.allowed:
            change.approvals = {repo: [user.login]}
        await service.store.save_memory_change(change)
        record = await service.pipeline.submit(
            make_action(
                ActionKind.MEMORY_CHANGE,
                repo,
                MemoryChangePayload(change_id=change.id),
                discriminator=change.id,
            )
        )
        await service.actuator.drain()
        done = await service.store.get_action(record.action.id) or record
        if done.status == ActionStatus.FAILED:
            raise HTTPException(
                502, _memory_write_failed(done.error or "unknown error")
            )
        stored = await service.store.get_memory_change(change.id)
        before = current.dump() if current else None
        return {
            "change": stored.model_dump(mode="json") if stored else None,
            "approved": decision.allowed,
            "gate": decision.model_dump(mode="json"),
            "diff": profile_diff(before, merged.data),
            "before": before,
            "after": merged.data,
        }

    @r.get("/repos/{repo:path}/rubric")
    async def get_rubric(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """The approved rubric and active stage goals (internal)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(404, f"{repo} has no approved profile")
        rubric = rubric_of(profile)
        goals = await service.knowledge.stage_goals(repo, profile)
        now = service.clock.now()
        return {
            "rubric": rubric.model_dump(mode="json"),
            "tiers": rubric.tier_names(),
            "stage_goals": [
                g.model_dump(mode="json") | {"live": g.is_live(now)} for g in goals
            ],
        }

    @r.get("/repos/{repo:path}/review-automation")
    async def review_automation(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """When reviews start on their own: only on request, periodically, or on every
        update; and whether updated PRs are re-reviewed."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        gate = await shows_gate(service, user, repo, profile)
        owner = await service.service_gate(user.login)
        review = profile.review
        return {
            "repo": repo,
            "trigger": review.trigger,
            "schedule": review.scan.schedule,
            "every_hours": hours_of(review.scan.schedule),
            "max_prs": review.scan.max_prs,
            "followups": review.scan.followups,
            # Reviews that start on their own run on the service's agents and test
            # machines: its owner sets when, beside the repository's maintainers.
            "can_configure": gate.allowed and owner.allowed,
            "reason": OWNER_ONLY_AUTOMATION if not owner.allowed else gate.reason,
        }

    @r.put("/repos/{repo:path}/review-automation")
    async def set_review_automation(
        request: Request,
        repo: str,
        body: AutomationBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Change it through the repository's settings layer: only the service's owner
        does, since such reviews run on the service's agents and test machines; when
        they also maintain the repository it applies at once. The memory gate holds
        any other change to it, from chat or the settings editor, for the owner."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        if not (await service.service_gate(user.login)).allowed:
            raise HTTPException(403, OWNER_ONLY_AUTOMATION)
        current = await service.profiles.active(repo)
        layer = parse_yaml(
            await service.a.memory.read_text(profile_path(repo)) or "", "settings"
        )
        review = dict(layer.get("review") or {})
        review["trigger"] = body.trigger
        review["scan"] = {
            **dict(review.get("scan") or {}),
            "schedule": cron_every(body.every_hours),
            "max_prs": body.max_prs,
            "followups": body.followups,
        }
        layer["review"] = review
        what = {
            "manual": "review only on request",
            "scan": f"review every {body.every_hours}h",
            "events": "review every update",
        }[body.trigger]
        await require_propose(service, user, repo)
        try:
            merged, change = await service.profiles.propose_memory_layer(
                repo, layer, user.login, f"review: {what}"
            )
        except ProfileError as e:
            raise HTTPException(422, str(e)) from e
        decision = await service.gate.check(
            repo, user.login, current, merged.profile, person=True
        )
        if decision.allowed:
            change.approvals = {repo: [user.login]}
        change.requested_by = user.login
        await service.store.save_memory_change(change)
        await service.submit_memory_change(change)
        stored = await service.store.get_memory_change(change.id)
        return {
            "applied": bool(stored and stored.state == "merged"),
            "change": stored.model_dump(mode="json") if stored else None,
            "reason": decision.reason,
        }

    @r.get("/repos/{repo:path}/review-guides")
    async def review_guides(
        request: Request,
        repo: str,
        refresh: bool = False,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """How the repository's PRs are reviewed (``review_setup``: the skill and the
        maintainers' instructions), how reviews are written, and how their agent
        judges a PR's quality: each guide as the repository sets it (``None`` for
        the default), and the defaults. ``refresh`` reads the repository's skills
        from GitHub again."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        gate = await shows_gate(service, user, repo, profile)
        return {
            "repo": repo,
            **await review_setup(service, repo, profile, refresh=refresh),
            "writing_guide": profile.review.writing_guide,
            "quality_guide": profile.review.quality_guide,
            "quick_quality": profile.review.quick_quality,
            "suggest_ci_gate": profile.review.suggest_ci_gate,
            "followup_mode": profile.review.followup_mode,
            "reproduce_mode": profile.review.reproduce_mode,
            "reproduce_guide": profile.review.reproduce_guide,
            "reproduce_min_score": profile.review.reproduce_min_score,
            "ci_gate_label": profile.label_for("ci_gate"),
            "quick_lessons": await quick_lessons(service.store, repo),
            "quick_misses": [
                m.model_dump() for m in await quick_misses(service.store, repo)
            ][-10:],
            "default_writing_guide": DEFAULT_WRITING_GUIDE,
            "default_quality_guide": DEFAULT_QUALITY_GUIDE,
            "can_configure": gate.allowed,
            "reason": gate.reason,
        }

    @r.put("/repos/{repo:path}/review-guides")
    async def set_review_guides(
        request: Request,
        repo: str,
        body: ReviewGuidesBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Change the guides through the repository's settings layer; a maintainer
        applies it by making it, anyone else proposes it."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        current = await service.profiles.active(repo)
        layer = parse_yaml(
            await service.a.memory.read_text(profile_path(repo)) or "", "settings"
        )
        review = dict(layer.get("review") or {})
        if body.skill is not None:
            choice = body.skill.strip()
            problem = check_skill_choice(
                choice,
                await repo_skills_of(service, repo, refresh=True),
                service_skills(Path(service.settings.skills_dir)),
            )
            if problem:
                raise HTTPException(422, problem)
            if choice == Review.model_fields["skill"].default:
                review.pop("skill", None)
            else:
                review["skill"] = choice
        if body.instructions is not None:
            told = body.instructions.strip()
            if told:
                review["instructions"] = told + "\n"
            else:
                review.pop("instructions", None)
        for key, text, default in (
            ("writing_guide", body.writing_guide, DEFAULT_WRITING_GUIDE),
            ("quality_guide", body.quality_guide, DEFAULT_QUALITY_GUIDE),
        ):
            text = (text or "").strip()
            if text and text != default.strip():
                review[key] = text + "\n"
            else:
                review.pop(key, None)
        if body.quick_quality:
            review.pop("quick_quality", None)
        else:
            review["quick_quality"] = False
        if body.suggest_ci_gate is not None:
            if body.suggest_ci_gate:
                review["suggest_ci_gate"] = True
            else:
                review.pop("suggest_ci_gate", None)
        if "followup_mode" in body.model_fields_set and body.followup_mode is not None:
            if body.followup_mode == Review.model_fields["followup_mode"].default:
                review.pop("followup_mode", None)
            else:
                review["followup_mode"] = body.followup_mode
        if (
            "reproduce_mode" in body.model_fields_set
            and body.reproduce_mode is not None
        ):
            if body.reproduce_mode == Review.model_fields["reproduce_mode"].default:
                review.pop("reproduce_mode", None)
            else:
                review["reproduce_mode"] = body.reproduce_mode
        if "reproduce_guide" in body.model_fields_set:
            told_repro = (body.reproduce_guide or "").strip()
            if told_repro:
                review["reproduce_guide"] = told_repro + "\n"
            else:
                review.pop("reproduce_guide", None)
        if "reproduce_min_score" in body.model_fields_set:
            if body.reproduce_min_score is not None:
                review["reproduce_min_score"] = body.reproduce_min_score
            else:
                review.pop("reproduce_min_score", None)
        if review:
            layer["review"] = review
        else:
            layer.pop("review", None)
        await require_propose(service, user, repo)
        try:
            merged, change = await service.profiles.propose_memory_layer(
                repo,
                layer,
                user.login,
                "review: how PRs are reviewed, written, and scored",
            )
        except ProfileError as e:
            raise HTTPException(422, str(e)) from e
        decision = await service.gate.check(
            repo, user.login, current, merged.profile, person=True
        )
        if decision.allowed:
            change.approvals = {repo: [user.login]}
        change.requested_by = user.login
        await service.store.save_memory_change(change)
        await service.submit_memory_change(change)
        stored = await service.store.get_memory_change(change.id)
        return {
            "applied": bool(stored and stored.state == "merged"),
            "change": stored.model_dump(mode="json") if stored else None,
            "reason": decision.reason,
        }

    @r.post("/repos/{repo:path}/pause")
    async def pause_repo(
        request: Request,
        repo: str,
        body: PauseBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await service.pipeline.set_paused(True, user.login, repo, body.reason)
        return {"paused": True}

    @r.post("/repos/{repo:path}/resume")
    async def resume_repo(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        decision = await service.gate.check(
            repo, user.login, await service.profiles.active(repo), person=True
        )
        if not decision.allowed:
            raise HTTPException(403, decision.reason)
        await service.pipeline.set_paused(False, user.login, repo)
        return {"paused": False}

    @r.get("/repos/{repo:path}/agreement")
    async def agreement(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        out = await agreement_scores(service, repo)
        profile = await service.profiles.active(repo)
        if profile is not None:
            gate = await shows_gate(service, user, repo, profile)
            levels = {}
            for kind in ActionKind:
                if kind.touches_repository:
                    rule = profile.policy.get(kind)
                    levels[str(kind)] = str(rule.level if rule else Autonomy.SHADOW)
            out["levels"] = levels
            out["can_configure"] = gate.allowed
        return out

    @r.put("/repos/{repo:path}/policy/{kind}")
    async def set_level(
        request: Request,
        repo: str,
        kind: str,
        body: LevelBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """How far one action kind may go on its own in the repository (off, record
        only, propose, auto), in its settings layer: a maintainer applies it by making
        it, anyone else proposes it. Conditions on the level are kept unless the caller
        supplies them."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        try:
            action_kind = ActionKind(kind)
        except ValueError as e:
            raise HTTPException(404, f"there is no action kind {kind!r}") from e
        if not action_kind.touches_repository:
            raise HTTPException(422, f"{kind} does not act on the repository")
        current = await service.profiles.active(repo)
        if current is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        layer = parse_yaml(
            await service.a.memory.read_text(profile_path(repo)) or "", "settings"
        )
        policy = dict(layer.get("policy") or {})
        rule = dict(policy.get(kind) or {})
        rule["level"] = str(body.level)
        if body.conditions is not None:
            cond = body.conditions.model_dump(mode="json", exclude_defaults=True)
            if cond:
                rule["conditions"] = cond
            else:
                rule.pop("conditions", None)
        if body.otherwise is not None:
            if body.otherwise != Autonomy.SHADOW:
                rule["otherwise"] = str(body.otherwise)
            else:
                rule.pop("otherwise", None)
        policy[kind] = rule
        layer["policy"] = policy
        await require_propose(service, user, repo)
        try:
            merged, change = await service.profiles.propose_memory_layer(
                repo, layer, user.login, f"policy: {kind} at {body.level}"
            )
        except ProfileError as e:
            raise HTTPException(422, str(e)) from e
        decision = await service.gate.check(
            repo, user.login, current, merged.profile, person=True
        )
        if decision.allowed:
            change.approvals = {repo: [user.login]}
        change.requested_by = user.login
        await service.store.save_memory_change(change)
        await service.submit_memory_change(change)
        stored = await service.store.get_memory_change(change.id)
        return {
            "applied": bool(stored and stored.state == "merged"),
            "change": stored.model_dump(mode="json") if stored else None,
            "reason": decision.reason,
        }

    # -- pull requests -------------------------------------------------------------------

    @r.get("/prs")
    async def prs(
        request: Request,
        repo: str | None = None,
        tier: str | None = None,
        state: str | None = None,
        mine: bool = False,
        reviewing: bool = False,
        user: User = Depends(current_user),
    ) -> Response:
        """The PRs of the person's repositories. A PR's ``assignees`` are its owners
        and reviewers here, who claimed the role or were assigned it; ``mine`` keeps
        the PRs the person owns, ``reviewing`` those they review. Roles come from
        the dashboard, and from the forge itself (``engine/poller.py:sync_roles``):
        a review request a person made there, and an assignee; the requests GitHub
        makes on its own for code owners give nobody a role."""
        service = service_of(request)
        repos_ = [repo] if repo else await visible_repos(service, user)
        if repo:
            await require_view(service, user, repo)
        key = ("prs", user.login.lower(), tuple(repos_), tier, state, mine, reviewing)

        async def compute() -> list[dict[str, Any]]:
            me = user.login.lower()

            async def _for_repo(name: str) -> list[dict[str, Any]]:
                # Everyone's rows of the repository, built once for all the tabs
                # that ask at the same moment; this person's filters and what they
                # may see follow.
                shared, acc, feishu_ok = await asyncio.gather(
                    request.app.state.recent.shared(
                        ("prs-rows", name), lambda name=name: pr_rows(service, name)
                    ),
                    access_of(service, user, name),
                    can_see_feishu(service, user, name),
                )
                if not shared:
                    return []
                # Internal scores only for who may see them (design 2.7).
                scored = acc.can(Grant.SEE_SCORES)
                out: list[dict[str, Any]] = []
                for row in shared:
                    if tier and (not scored or row["tier"] != tier):
                        continue
                    if state and row["review_state"] != state:
                        continue
                    if mine and not row_holds(row, me, "owner"):
                        continue
                    if reviewing and not row_holds(row, me, "reviewer"):
                        continue
                    row = dict(row)
                    if not scored:
                        row.update(UNSCORED)
                    if not feishu_ok:
                        row["mainline"] = None
                    out.append(row)
                return out

            per_repo = await asyncio.gather(*(_for_repo(name) for name in repos_))
            rows = [row for chunk in per_repo for row in chunk]
            rows.sort(key=lambda x: (x["_rank"], -x["number"]))
            for row in rows:
                del row["_rank"]
            return rows

        return await request.app.state.recent.json(key, compute)

    @r.post("/reviews")
    async def request_reviews(
        request: Request, body: ReviewsBody, user: User = Depends(current_user)
    ) -> list[dict[str, Any]]:
        """Run a review or follow-up for each selected PR; drafts go to the requester's inbox."""
        service = service_of(request)
        out = []
        for target in body.prs[:50]:
            await require_view(service, user, target.repo)
            out.append(
                await _request_review(
                    service,
                    user,
                    target.repo,
                    target.number,
                    body.agent,
                    reproduce=body.reproduce,
                    fresh=body.fresh,
                )
            )
        return out

    @r.post("/prs/refresh")
    async def refresh_prs(
        request: Request, body: RefreshBody, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Read the PRs of ``body.repos`` (every repository the user sees when empty)
        from GitHub now, in the background, instead of at the next poll."""
        service = service_of(request)
        visible = await visible_repos(service, user)
        repos = [r_ for r_ in body.repos if r_ in visible] if body.repos else visible
        active = {rec.repo for rec in await service.store.list_repos() if rec.active}
        started, running = [], []
        for repo in repos:
            if repo not in active:
                continue
            (started if service.poll_now(repo) else running).append(repo)
        return {"started": started, "running": running}

    @r.post("/prs/{repo:path}/{number:int}/refresh")
    async def refresh_pr(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Read one PR from GitHub now and publish what changed."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        record = await service.store.get_repo(repo)
        if record is None or not record.active or not service.serves(repo):
            raise HTTPException(
                409, f"the service does not read {repo} until its profile is approved"
            )
        events = await service.poller.poll_pr(repo, number)
        return {"changes": [str(e.kind) for e in events]}

    @r.post("/evaluations")
    async def request_evaluations(
        request: Request, body: EvaluationsBody, user: User = Depends(current_user)
    ) -> list[dict[str, Any]]:
        """Score each PR's priority again, every dimension, with the repository's
        lessons as they are now. A PR already being re-scored on request joins that
        job instead of starting another."""
        service = service_of(request)
        targets = body.prs[:MAX_EVALUATIONS]
        for target in targets:
            await require_view(service, user, target.repo)
            await require_grant(
                service, user, target.repo, Grant.SCORE, "have PRs scored again"
            )
        return await start_evaluations(
            service, user.login, [(t.repo, t.number) for t in targets], "dashboard"
        )

    @r.post("/quality")
    async def request_quality(
        request: Request, body: QualityBody, user: User = Depends(current_user)
    ) -> list[dict[str, Any]]:
        """Have an agent score each PR's quality with the repository's quality guide
        as it is now: a reviewed PR from its latest review, any other (or every one,
        with ``quick``) quickly from its diff. A PR being scored already joins that
        job instead of starting another."""
        service = service_of(request)
        targets = body.prs[:MAX_EVALUATIONS]
        for target in targets:
            await require_view(service, user, target.repo)
            await require_grant(
                service, user, target.repo, Grant.SCORE, "have PRs scored again"
            )
        running = {
            (job.repo, job.number): job
            for job in await service.store.list_jobs(
                [JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING], limit=5000
            )
            if job.playbook in ("quality", "quick_quality")
        }
        # One PR is scored at once in the agent pool, for the person waiting on it;
        # many go to the background pool when they need only a quick score, so a
        # whole view never holds up the reviews in the agent pool.
        many = len(targets) > 1
        out = []
        for target in targets:
            job = running.get((target.repo, target.number))
            if job is not None:
                first = job.events[0].get("id") if job.events else None
                out.append(
                    {
                        "repo": target.repo,
                        "number": target.number,
                        "run": "joined",
                        "event": first or job.id,
                    }
                )
                continue
            chain = review_chain(
                await service.store.list_actions(
                    repo=target.repo,
                    number=target.number,
                    kinds=[ActionKind.REVIEW_POST],
                    limit=500,
                )
            )
            snapshot = await service.store.get_snapshot(target.repo, target.number)
            moved = bool(chain) and (
                snapshot is not None
                and not same_commit(chain[-1].action.head_sha, snapshot.head_sha)
            )
            # No review, or new commits since it: the new head gets a quick score.
            quickly = body.quick or not chain or moved
            event = Event(
                kind=EventKind.QUICK_QUALITY
                if many and quickly
                else EventKind.QUALITY_REQUESTED,
                repo=target.repo,
                number=target.number,
                payload={"by": user.login, "quick": quickly},
                source="dashboard",
            )
            await service.bus.publish(event)
            out.append(
                {
                    "repo": target.repo,
                    "number": target.number,
                    "run": "score",
                    "event": event.id,
                }
            )
        return out

    @r.get("/prs/{repo:path}/{number:int}")
    async def pr_detail(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        profile = await service.profiles.active(repo)
        # What the timeline, the Fix button, and the reviews' comments read.
        actions = await service.store.list_actions(
            repo=repo, number=number, limit=200, payload=TIMELINE_PAYLOAD
        )
        proposals = {
            p.action_id: p for p in await service.store.list_proposals(repo=repo)
        }
        arm = await service.store.get_arm(repo, number)
        gate = None
        if profile is not None and arm is not None:
            info, known, (_, co_rules) = await asyncio.gather(
                service.view_repo(repo),
                permissions_of(service, repo, [r_.author for r_ in pr.reviews]),
                service.view_codeowners(
                    repo, profile.people.codeowners, pr.base_ref or None
                ),
            )
            perms = {r_.author: known[r_.author.lower()] for r_ in pr.reviews}
            on_default = (
                not pr.base_ref
                or not info.default_branch
                or pr.base_ref == info.default_branch
            )
            owners_waiting = (
                code_owner_report(co_rules, pr).waiting
                if info.requires_code_owner_reviews and on_default and pr.files
                else None
            )
            gate = evaluate_merge_gate(
                pr,
                profile,
                info,
                arm,
                perms,
                service.info.identities,
                {},
                False,
                service.clock.now(),
                code_owners_waiting=owners_waiting,
            ).model_dump(mode="json")
        cls = classify_review_state(
            pr,
            service.info.identities
            | set(profile.people.review_identities if profile else []),
            profile.comments.legacy_markers if profile else [],
            own_actions=await service.posted_as_people(repo),
        )
        scored = (await access_of(service, user, repo)).can(Grant.SEE_SCORES)
        ev = await service.store.get_evaluation(repo, number)
        quality = review_quality(
            await service.store.list_actions(
                repo=repo,
                number=number,
                kinds=[ActionKind.REVIEW_POST],
                limit=500,
                payload=QUALITY_PAYLOAD,
            ),
            await assessed_quality(service.store, repo, number),
        )
        from ..playbooks.classify import resolve_taxonomy
        from ..playbooks.mainline_sync import load_alignments
        from .mainlines import pr_mainline_row
        from .taxonomy import classification_row, related_prs_for

        pr_cls = await service.store.get_pr_classification(repo, number)
        taxonomy, _ = await resolve_taxonomy(service.knowledge, service.store, repo)
        feishu_ok = await can_see_feishu(service, user, repo)
        roadmap = await service.knowledge.mainlines(repo) if feishu_ok else None
        alignments = await load_alignments(service.store, repo) if feishu_ok else {}
        topics_by_id = {
            tp.id: tp
            for tp in await service.store.list_pr_topics(repo, active_only=True)
        }
        related = await related_prs_for(
            service, repo, number, cls=pr_cls, topics=topics_by_id
        )
        assignees = await service.store.list_assignees(repo, number)
        return {
            "pr": pr.model_dump(mode="json"),
            "assignees": await _assignees(service, repo, number),
            "can_resolve": holds(assignees, user.login, "owner")
            or (await access_of(service, user, repo)).can(Grant.PR_ASSIGN),
            "review_state": cls.model_dump(mode="json"),
            # Review starts a review of the person's own beside others' reviews.
            "own_review": await may_review_own(
                service, user.login, repo, number, str(cls.state)
            ),
            "evaluation": ev.model_dump(mode="json") if ev and scored else None,
            "classification": classification_row(pr_cls, taxonomy, topics_by_id),
            "mainline": (
                pr_mainline_row(
                    number,
                    roadmap,
                    alignments,
                    category_id=pr_cls.effective_category if pr_cls else None,
                    topic_id=pr_cls.effective_topic if pr_cls else None,
                )
                if feishu_ok
                else None
            ),
            "related_prs": related,
            "quality": quality.model_dump(mode="json") if quality and scored else None,
            "quick_quality": quick.model_dump(mode="json")
            if scored and (quick := await quick_quality(service.store, repo, number))
            else None,
            "actions": [timeline_row(a, proposals.get(a.action.id)) for a in actions],
            "reviews": [
                {
                    **r_.model_dump(mode="json"),
                    # Its inline comments, from the review the service posted.
                    "comments": next(
                        (
                            a.action.payload.get("comments") or []
                            for a in actions
                            if a.action.id == r_.action_id
                        ),
                        [],
                    ),
                }
                for r_ in await service.store.list_review_records(repo, number)
            ],
            "ci": [
                o.model_dump(mode="json")
                for o in await service.store.list_ci_observations(repo)
                if o.number == number
            ],
            "hygiene": await service.store.get_state(hygiene_key(repo, number)),
            "arm": arm.model_dump(mode="json") if arm else None,
            "merge_queue": await _merge_queue(service, repo) if arm else None,
            "gate": gate,
            "run_ci": plan_run_ci(
                pr,
                profile.label_for("ci_gate") if profile else None,
                profile.ci.start if profile else None,
                prior=await load_prior_failure(service.store, repo, number),
            ).model_dump(mode="json"),
            "ci_failed": [c.name for c in failing_checks(pr, profile)]
            if profile
            else [c.name for c in pr.checks if c.failed],
            # The CI as the merge schedule and GitHub read it: the newest run of each
            # workflow, the repository's gate and summary jobs aside.
            "ci_status": _ci_summary(pr, profile),
        }

    @r.get("/prs/{repo:path}/{number:int}/progress")
    async def pr_progress(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """How the PR's review goes, for its owners: its reviewers (those assigned
        here first, then anyone else who reviewed or opened a thread) with their
        verdict, whether they are code owners, and how many of their review threads
        are resolved; the share of all threads resolved; the approvals and the
        approvals the branch needs; the code owners' approvals (each owner's verdict
        and how many parts of the change an owner approved); and a timeline of the
        PR's opening, the roles people took here, each review with its threads and
        how many are resolved now, and the pushes between reviews."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        assignees = await service.store.list_assignees(repo, number)
        progress = review_progress(
            pr,
            assignees,
            load_checks(await service.store.get_state(checks_key(repo, number))),
        )
        info = await service.view_repo(repo)
        on_default = info.default_branch == pr.base_ref
        profile = await service.profiles.active(repo)
        location, rules = await read_codeowners(
            service, repo, profile.people.codeowners if profile else None, pr.base_ref
        )
        owners = code_owner_report(rules, pr)
        owner_logins = {o.login.lower() for o in owners.people if not o.team}
        status = await approvals_of(service, repo, pr, owners)
        summary = approval_summary(status, progress)
        return {
            **progress.model_dump(mode="json", exclude={"reviewers"}),
            "addressed": progress.addressed,
            "reviewers": [
                {
                    **r.model_dump(mode="json", exclude={"comments"}),
                    "addressed": r.addressed,
                    "code_owner": r.login.lower() in owner_logins,
                    "comments": [
                        {**c.model_dump(mode="json"), "done": c.done}
                        for c in r.comments
                    ],
                }
                for r in progress.reviewers
            ],
            "can_resolve": holds(assignees, user.login, "owner")
            or (await access_of(service, user, repo)).can(Grant.PR_ASSIGN),
            "signed_in": await service.can_post_as(user.login),
            "comment_checks": profile.review.comments.check if profile else None,
            "required_approvals": info.required_approvals if on_default else None,
            "code_owners": {
                "file": location,
                "required": info.requires_code_owner_reviews if on_default else None,
                "parts": len(owners.parts),
                "approved_parts": sum(1 for p in owners.parts if p.approved_by),
                "people": [o.model_dump(mode="json") for o in owners.people],
                "waiting": owners.waiting,
            },
            "approvals": status.model_dump(mode="json"),
            "approval": summary.model_dump(mode="json"),
            "completeness": completeness(progress, summary).model_dump(mode="json"),
            "head": pr.head_sha,
        }

    @r.post("/prs/{repo:path}/{number:int}/comment-check")
    async def check_comments(
        request: Request,
        repo: str,
        number: int,
        body: CommentCheckBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Check the PR's open review comments against its code now: those named in
        ``thread_ids`` (checked again even at the same head), or every one not
        checked at its head. An agent reads only each comment and the code around
        it; nothing is posted."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_review(service, user, repo, number)
        if await service.store.get_snapshot(repo, number) is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        event = Event(
            kind=EventKind.COMMENT_CHECK,
            repo=repo,
            number=number,
            payload={
                "by": user.login,
                "thread_ids": body.thread_ids,
                "source": "dashboard",
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"event": event.id}

    async def resolve_as(
        service: Any, user: User, repo: str, pr: Any, thread: Any
    ) -> dict[str, Any]:
        """Resolve ``thread`` on the forge as ``user``, with their own sign-in:
        maintainers of the repository and the PR's owners resolve any thread, a
        reviewer their own. The service's account never resolves one.

        Raises:
            HTTPException: 403 when ``user`` may not resolve it, or has no sign-in
                of their own to resolve it with.
        """
        opener = thread.comments[0].author if thread.comments else ""
        if not (
            opener.lower() == user.login.lower()
            or (await access_of(service, user, repo)).can(Grant.PR_ASSIGN)
            or holds(
                await service.store.list_assignees(repo, pr.number),
                user.login,
                "owner",
            )
        ):
            raise HTTPException(
                403,
                "only maintainers, the PR's owners, and the comment's author resolve it",
            )
        if not await service.can_post_as(user.login):
            raise HTTPException(
                403, "sign in with GitHub, so the comment is resolved by you"
            )
        record = await _run_now(
            service,
            user,
            make_action(
                ActionKind.THREAD_RESOLVE,
                repo,
                ThreadResolvePayload(thread_id=thread.id, path=thread.path),
                number=pr.number,
                head_sha=pr.head_sha,
                discriminator=thread.id,
                rationale=f"{user.login} resolved a review comment",
                draft_for=user.login,
                provenance=Provenance(requested_by=user.login),
            ),
            as_them=True,
        )
        return {
            "status": record.status,
            "error": record.error,
            "reason": record.decision.reason if record.decision else None,
        }

    @r.post("/prs/{repo:path}/{number:int}/threads/{thread_id}/resolve")
    async def resolve_thread(
        request: Request,
        repo: str,
        number: int,
        thread_id: str,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Resolve one review thread on the forge, as the person who pressed the
        button (``resolve_as``)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        thread = (
            next((t for t in pr.threads if t.id == thread_id), None) if pr else None
        )
        if pr is None or thread is None:
            raise HTTPException(404, "no such review thread on this PR")
        return await resolve_as(service, user, repo, pr, thread)

    @r.post("/prs/{repo:path}/{number:int}/threads/resolve")
    async def resolve_threads(
        request: Request,
        repo: str,
        number: int,
        body: ResolveThreadsBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Resolve several review threads at once, each as for one (``resolve_as``):
        those already resolved, gone, or not the person's to resolve are left and
        named in ``skipped`` with why; ``resolved`` counts the rest that went out."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        if not await service.can_post_as(user.login):
            raise HTTPException(
                403, "sign in with GitHub, so the comments are resolved by you"
            )
        threads = {t.id: t for t in pr.threads}
        resolved = 0
        skipped: list[dict[str, str]] = []
        for thread_id in dict.fromkeys(body.thread_ids):
            thread = threads.get(thread_id)
            if thread is None or thread.is_resolved:
                skipped.append(
                    {
                        "thread_id": thread_id,
                        "reason": "already resolved"
                        if thread is not None
                        else "no such review thread on this PR",
                    }
                )
                continue
            try:
                out = await resolve_as(service, user, repo, pr, thread)
            except HTTPException as e:
                skipped.append({"thread_id": thread_id, "reason": str(e.detail)})
                continue
            if out["status"] in ("queued", "intent", "executed"):
                resolved += 1
            else:
                skipped.append(
                    {
                        "thread_id": thread_id,
                        "reason": out["error"] or out["reason"] or out["status"],
                    }
                )
        return {"resolved": resolved, "skipped": skipped}

    @r.get("/prs/{repo:path}/{number:int}/code-owners")
    async def pr_code_owners(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Who owns the files the PR changes under CODEOWNERS (read from its base
        branch, as GitHub does), part by part, and where each owner stands: their
        latest verdict, whether GitHub asks them for a review, how many of the files
        are theirs. ``required`` says whether the branch makes a merge wait for a code
        owner's approval of each part (``null`` when unreadable); ``requested`` lists
        the others GitHub asks to review. This is whom to ask for the approvals a
        merge waits on; code owners are not the PR's owners here (``assignees``)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        profile = await service.profiles.active(repo)
        location, rules = await read_codeowners(
            service, repo, profile.people.codeowners if profile else None, pr.base_ref
        )
        report = code_owner_report(rules, pr)
        required: bool | None = None
        if location:
            info = await service.view_repo(repo)
            if info.default_branch == pr.base_ref:
                required = info.requires_code_owner_reviews
        owners = {o.login.lower() for o in report.people}
        return {
            "file": location,
            "base": pr.base_ref,
            "required": required,
            **report.model_dump(mode="json"),
            "approvals": await approvals_view(service, repo, pr, report),
            "requested": [
                r_
                for r_ in pr.requested_reviewers
                if r_.lower() not in owners and not is_bot_login(r_)
            ],
        }

    @r.post("/prs/{repo:path}/{number:int}/approve")
    async def approve_pr(
        request: Request,
        repo: str,
        number: int,
        body: ApprovePrBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Approve the PR on GitHub as the person who pressed the button, with their
        own sign-in; the press is the approval, under the repository's
        ``pr.approve`` rule. The service's account never approves (hard limit), and
        whether the approval counts is GitHub's rule for that person."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        if not await service.can_post_as(user.login):
            raise HTTPException(
                403, "sign in with GitHub, so the approval comes from you"
            )
        pr = await service.a.forge.get_pr(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(409, f"{repo}#{number} is not open")
        if pr.author.lower() == user.login.lower():
            raise HTTPException(409, "GitHub does not let you approve your own PR")
        if body.head and not same_commit(pr.head_sha, body.head):
            raise HTTPException(
                409,
                f"the PR moved to {pr.head_sha[:7]} since you looked; read the new "
                "commits, then approve",
            )
        # A comment after an approval leaves the approval standing, as on GitHub.
        mine = [
            r_
            for r_ in pr.reviews
            if r_.author.lower() == user.login.lower()
            and r_.state != ReviewEventState.COMMENTED
        ]
        if (
            mine
            and mine[-1].state == ReviewEventState.APPROVED
            and same_commit(mine[-1].commit_sha, pr.head_sha)
        ):
            raise HTTPException(409, "you already approved this head")
        record = await _run_now(
            service,
            user,
            make_action(
                ActionKind.PR_APPROVE,
                repo,
                ApprovePrPayload(body=body.body),
                number=number,
                head_sha=pr.head_sha,
                discriminator=f"approve:{user.login.lower()}:{new_id('req')}",
                rationale=f"{user.login} pressed Approve",
                draft_for=user.login,
                provenance=Provenance(requested_by=user.login),
            ),
            as_them=True,
        )
        return {
            "status": record.status,
            "error": record.error,
            "reason": record.decision.reason if record.decision else None,
            "rule": record.decision.rule if record.decision else None,
            "action": record.action.id,
        }

    @r.post("/prs/{repo:path}/{number:int}/merge-base")
    async def merge_base(
        request: Request,
        repo: str,
        number: int,
        body: MergeBaseBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Bring the PR's base branch into it, as the person who pressed the button.
        Without conflicts GitHub updates the branch at once (the press is the
        approval), and the answer says how that went, waiting for it up to
        ``OUTCOME_WAIT_SECONDS``; with conflicts — reported up front, or when the
        forge refuses the update for a merge conflict — an agent resolves them and
        the merge comes back as a draft for them to read and push."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        if not await service.can_post_as(user.login):
            raise HTTPException(
                403, "sign in with GitHub, so the merge is pushed as you"
            )
        pr = await service.a.forge.get_pr(
            repo, number
        ) or await service.store.get_snapshot(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(409, f"{repo}#{number} is not open")
        if pr.mergeable != Mergeable.CONFLICTING:
            record = await _run_now(
                service,
                user,
                make_action(
                    ActionKind.PR_UPDATE_BRANCH,
                    repo,
                    UpdateBranchPayload(),
                    number=number,
                    head_sha=pr.head_sha,
                    discriminator=f"merge-base:{new_id('req')}",
                    rationale=f"{user.login} pressed Merge {pr.base_ref}",
                    draft_for=user.login,
                ),
                as_them=True,
            )
            record = await _outcome(service, record)
            if not _is_merge_conflict(record):
                return {
                    "run": "update",
                    "status": record.status,
                    "error": record.error,
                    "action": record.action.id,
                }
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={"command": "merge_base", "by": user.login, "agent": body.agent},
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"run": "resolve", "event": event.id}

    @r.get("/prs/{repo:path}/{number:int}/merge-now")
    async def merge_options(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """What merging the PR from its page offers: the methods the repository
        allows (``null`` when the forge does not say), the one to choose first (the
        profile's ``merge.method`` when allowed), the commit title and message the
        profile's merge settings make, and how many commits of its base the branch
        lacks (``behind``, ``null`` when unknown), so the page offers to merge the
        base only into a branch behind it."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        profile = await service.profiles.active(repo)
        info = await service.view_repo(repo)
        methods = info.merge_methods
        wanted = profile.merge.method if profile else "squash"
        method = wanted if methods is None or wanted in methods else methods[0]
        if profile is not None:
            subject, message = squash_message(pr, profile)
        else:
            subject, message = f"{pr.title} (#{pr.number})", ""
        behind = (
            await service.view_behind(repo, pr.base_ref, pr.head_sha)
            if pr.state == PrState.OPEN
            else None
        )
        return {
            "methods": methods,
            "method": method if methods != [] else None,
            "subject": subject,
            "body": message,
            "behind": behind,
        }

    @r.post("/prs/{repo:path}/{number:int}/merge-now")
    async def merge_pr(
        request: Request,
        repo: str,
        number: int,
        body: MergePrBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Merge the PR into its base now, as the person who pressed Merge, with
        their own sign-in. The press is the approval: it runs whatever the
        repository's ``pr.merge`` level, except ``off``, and without the service's
        merge gate; GitHub decides whether it may merge (mergeable, branch rules,
        the person's access). A head newer than the one they saw refuses it."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        if not await service.can_post_as(user.login):
            raise HTTPException(403, "sign in with GitHub, so the merge comes from you")
        pr = await service.a.forge.get_pr(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(409, f"{repo}#{number} is not open")
        if not same_commit(pr.head_sha, body.head):
            raise HTTPException(
                409,
                f"the PR moved to {pr.head_sha[:7]} since you looked; read the new "
                "commits, then merge",
            )
        if pr.is_draft:
            raise HTTPException(409, "a draft PR does not merge; mark it ready first")
        if pr.mergeable != Mergeable.MERGEABLE:
            raise HTTPException(
                409,
                f"it conflicts with {pr.base_ref}; resolve the conflicts first"
                if pr.mergeable == Mergeable.CONFLICTING
                else "GitHub has not worked out yet whether it merges cleanly; "
                "try again in a moment",
            )
        methods = (await service.a.forge.get_repo(repo)).merge_methods
        if methods is not None and body.method not in methods:
            raise HTTPException(
                409,
                f"{repo} does not allow {body.method} merges; it allows "
                + (", ".join(methods) or "none"),
            )
        if body.method != "rebase" and not body.subject.strip():
            raise HTTPException(422, "the commit needs a title")
        record = await _run_now(
            service,
            user,
            make_action(
                ActionKind.PR_MERGE,
                repo,
                MergePayload(
                    method=body.method,
                    subject=body.subject.strip() or pr.title,
                    body=body.body,
                ),
                number=number,
                head_sha=pr.head_sha,
                discriminator=f"merge:{user.login.lower()}:{new_id('req')}",
                rationale=f"{user.login} pressed Merge",
                draft_for=user.login,
                provenance=Provenance(requested_by=user.login),
            ),
            as_them=True,
        )
        return {
            "status": record.status,
            "error": record.error,
            "reason": record.decision.reason if record.decision else None,
            "rule": record.decision.rule if record.decision else None,
            "action": record.action.id,
        }

    @r.post("/prs/{repo:path}/{number:int}/edit")
    async def edit_pr(
        request: Request,
        repo: str,
        number: int,
        body: EditPrBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Set the PR's title and description, as the person who saved them, with
        their own sign-in; saving is the approval, under the repository's
        ``pr.edit`` rule. GitHub decides whether they may (the author, or someone
        with write access)."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        if not await service.can_post_as(user.login):
            raise HTTPException(403, "sign in with GitHub, so the edit comes from you")
        pr = await service.a.forge.get_pr(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(409, f"{repo}#{number} is not open")
        record = await _run_now(
            service,
            user,
            make_action(
                ActionKind.PR_EDIT,
                repo,
                PrEditPayload(title=body.title.strip(), body=body.body),
                number=number,
                head_sha=pr.head_sha,
                discriminator=f"edit:{user.login.lower()}:{new_id('req')}",
                rationale=f"{user.login} edited the title and description",
                draft_for=user.login,
                provenance=Provenance(requested_by=user.login),
            ),
            as_them=True,
        )
        return {
            "status": record.status,
            "error": record.error,
            "reason": record.decision.reason if record.decision else None,
            "action": record.action.id,
        }

    @r.post("/prs/{repo:path}/{number:int}/ci")
    async def run_ci(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Get CI going on the PR's head: add the CI gate label when the repository
        starts its full CI on one and the PR lacks it, else rerun the failed runs.
        The click is the person's approval; the policy still decides (pauses, the
        gate budget, the rerun limit), and the audit log records them."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        pr = await service.a.forge.get_pr(
            repo, number
        ) or await service.store.get_snapshot(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(409, f"{repo}#{number} is not open")
        prior = await load_prior_failure(service.store, repo, number)
        plan = plan_run_ci(
            pr, profile.label_for("ci_gate"), profile.ci.start, prior=prior
        )
        if plan.state == "approval":
            # Approving runs the contributor's code on CI: it is the person's own.
            if not await service.can_post_as(user.login):
                raise HTTPException(
                    403, "sign in with GitHub, so the approval comes from you"
                )
            record = await _run_now(
                service,
                user,
                make_action(
                    ActionKind.CI_APPROVE_RUN,
                    repo,
                    ApproveRunsPayload(
                        run_ids=plan.approve_runs, workflows=plan.waiting
                    ),
                    number=number,
                    head_sha=pr.head_sha,
                    discriminator="approve-ci:"
                    + ",".join(str(r) for r in plan.approve_runs),
                    rationale=f"{user.login} approved running "
                    + ", ".join(plan.waiting),
                    draft_for=user.login,
                    provenance=Provenance(requested_by=user.login),
                ),
                as_them=True,
            )
            return {
                "plan": plan.model_dump(mode="json"),
                "actions": [
                    {
                        "id": record.action.id,
                        "kind": record.action.kind,
                        "status": record.status,
                        "error": record.error,
                    }
                ],
            }
        if not plan.can_run:
            raise HTTPException(
                409,
                {
                    "running": "CI is already running at this commit",
                    "passed": "CI passed at this commit; there is nothing to run",
                    "none": "no CI ran at this commit that a rerun could start: it "
                    "starts on a push or on its gate label, and a run its gate "
                    "stopped before the label came stops again when rerun",
                }[plan.state],
            )
        actions = (
            [
                make_action(
                    ActionKind.LABEL_CI_GATE,
                    repo,
                    LabelPayload(roles=["ci_gate"]),
                    number=number,
                    head_sha=pr.head_sha,
                    discriminator="run-ci",
                    rationale=f"{user.login} pressed Run CI",
                    draft_for=user.login,
                )
            ]
            if plan.state == "gated"
            else [
                make_action(
                    ActionKind.CI_RERUN_FAILED,
                    repo,
                    RerunPayload(
                        run_id=run.run_id,
                        workflow=run.workflow,
                        attempt=run.attempt,
                        requested=True,
                    ),
                    number=number,
                    head_sha=pr.head_sha,
                    discriminator=f"run-ci:{run.run_id}:{run.attempt or 1}",
                    rationale=f"{user.login} pressed Run CI",
                    draft_for=user.login,
                )
                for run in plan.reruns
            ]
        )
        results = [await _run_now(service, user, a) for a in actions]
        return {
            "plan": plan.model_dump(mode="json"),
            "actions": [
                {
                    "id": r.action.id,
                    "kind": r.action.kind,
                    "status": r.status,
                    "error": r.error,
                }
                for r in results
            ],
        }

    diffs: dict[tuple[str, int, str], str] = {}

    async def _pr_diff_text(service: Service, pr: Any) -> str:
        key = (pr.repo, pr.number, pr.head_sha)
        text = diffs.get(key)
        if text is None:
            text = (await service.a.forge.get_pr_diff(pr.repo, pr.number)) or ""
            text = text[:MAX_DIFF]
            diffs[key] = text
            while len(diffs) > 64:
                diffs.pop(next(iter(diffs)))
        return text

    @r.get("/prs/{repo:path}/{number:int}/diff")
    async def pr_diff(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """The PR's diff at its current head, so drafts can show comments in place."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        text = await _pr_diff_text(service, pr)
        return {"sha": pr.head_sha, "diff": text, "truncated": len(text) >= MAX_DIFF}

    @r.post("/prs/{repo:path}/{number:int}/override")
    async def override(
        request: Request,
        repo: str,
        number: int,
        body: OverrideBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_grant(service, user, repo, Grant.PRIORITY, "override priorities")
        if not body.reason.strip():
            raise HTTPException(422, "an override needs a reason")
        profile = await service.profiles.active(repo)
        pr = await service.store.get_snapshot(repo, number)
        if profile is None or pr is None:
            raise HTTPException(404, "unknown PR or repository without a profile")
        rubric = rubric_of(profile)
        before = await service.store.get_evaluation(repo, number) or Evaluation(
            repo=repo, number=number, title=pr.title
        )
        update: dict[str, Any] = {
            "override_reason": body.reason,
            "override_by": user.login,
            "override_at": service.clock.now(),
        }
        if body.scores is not None:
            unknown = sorted(set(body.scores) - set(rubric.dimensions))
            if unknown:
                raise HTTPException(422, f"unknown dimensions {unknown}")
            update["scores"] = {**before.scores, **body.scores}
        if body.manual_boost is not None:
            update["manual_boost"] = body.manual_boost
        if body.tier is not None:
            if body.tier not in rubric.tier_names() and body.tier != "":
                raise HTTPException(422, f"unknown tier {body.tier}")
            update["tier_override"] = body.tier or None
        goals = await service.knowledge.stage_goals(repo, profile)
        state = classify_review_state(
            pr,
            service.info.identities,
            profile.comments.legacy_markers,
            own_actions=await service.posted_as_people(repo),
        ).state
        after = recompute(
            before.model_copy(update=update),
            rubric,
            goals,
            haystack(pr, before, state),
            service.clock.now(),
        )
        await service.store.save_evaluation(after)
        payload = {
            "number": number,
            "before": {
                "tier": before.tier,
                "total": before.total,
                "scores": before.scores,
            },
            "after": {
                "tier": after.tier,
                "total": after.total,
                "scores": after.scores,
                "manual_boost": after.manual_boost,
            },
            "reason": body.reason,
            "by": user.login,
        }
        await service.store.add_signal(
            Signal(
                kind=SignalKind.PRIORITY_OVERRIDE,
                repo=repo,
                number=number,
                source=user.login,
                payload=payload,
            )
        )
        await service.bus.publish(
            Event(
                kind=EventKind.PRIORITY_OVERRIDDEN,
                repo=repo,
                number=number,
                payload=payload,
                source="dashboard",
            )
        )
        return after.model_dump(mode="json")

    @r.post("/prs/{repo:path}/{number:int}/claim")
    async def claim(
        request: Request,
        repo: str,
        number: int,
        body: ClaimBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Take a role on the PR yourself: own it (answer for its progress) or review
        it; others who hold the role stay."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        role = body.role if body else "reviewer"
        await service.store.add_assignee(
            PrAssignee(
                repo=repo, number=number, login=user.login, role=role, by=user.login
            )
        )
        return {"assignees": await _assignees(service, repo, number)}

    @r.delete("/prs/{repo:path}/{number:int}/claim")
    async def unclaim(
        request: Request,
        repo: str,
        number: int,
        role: PrRole = Query(default="reviewer"),
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Give up your role on the PR, whether you claimed it or were assigned."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await service.store.remove_assignee(repo, number, user.login, role)
        return {"assignees": await _assignees(service, repo, number)}

    @r.post("/prs/{repo:path}/{number:int}/assignees")
    async def assign(
        request: Request,
        repo: str,
        number: int,
        body: AssignBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Assign people a role on the PR (design 2.3): owners by maintainers of the
        repository, reviewers by them or by the PR's owners. A login need not have
        signed in here, but it must be a GitHub user who can see the repository. For
        reviewers with ``request_review``, their review is also requested on GitHub,
        as the repository's ``pr.request_reviewers`` rule allows, skipping the PR's
        author, users already requested, and reviewers who already approved the
        current head commit."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        if not (await access_of(service, user, repo)).can(Grant.PR_ASSIGN) and not (
            body.role == "reviewer"
            and holds(
                await service.store.list_assignees(repo, number), user.login, "owner"
            )
        ):
            raise HTTPException(
                403,
                f"only maintainers of {repo} assign owners"
                if body.role == "owner"
                else f"only maintainers of {repo} and the PR's owners assign reviewers",
            )
        logins: list[str] = []
        for raw in body.logins:
            try:
                login = check_login(raw)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
            if not (await service.a.forge.get_permission(repo, login)).at_least(
                Permission.READ
            ):
                raise HTTPException(
                    422, f"{login} is not a GitHub user who can see {repo}"
                )
            if login.lower() not in {x.lower() for x in logins}:
                logins.append(login)
        for login in logins:
            await service.store.add_assignee(
                PrAssignee(
                    repo=repo,
                    number=number,
                    login=login,
                    role=body.role,
                    kind="assigned",
                    by=user.login,
                )
            )
        await service.store.add_audit(
            AuditEntry(
                kind="assign",
                repo=repo,
                number=number,
                actor=user.login,
                summary=f"assigned {', '.join(logins)} as {body.role}"
                f"{'s' if len(logins) > 1 else ''}",
            )
        )
        requested: dict[str, Any] | None = None
        requested_already = {r.lower() for r in pr.requested_reviewers}
        approved = approved_at_head(pr)
        ask = [
            lg
            for lg in logins
            if lg.lower() != pr.author.lower()
            and lg.lower() not in requested_already
            and lg.lower() not in approved
        ]
        if (
            body.role == "reviewer"
            and body.request_review
            and ask
            and pr.state == PrState.OPEN
        ):
            record = await _run_now(
                service,
                user,
                make_action(
                    ActionKind.PR_REQUEST_REVIEWERS,
                    repo,
                    RequestReviewersPayload(logins=ask),
                    number=number,
                    head_sha=pr.head_sha,
                    discriminator=f"assign:{','.join(sorted(x.lower() for x in ask))}",
                    rationale=f"{user.login} assigned {', '.join(ask)}",
                    draft_for=user.login,
                    provenance=Provenance(requested_by=user.login),
                ),
            )
            requested = {
                "status": record.status,
                "error": record.error,
                "reason": record.decision.reason if record.decision else None,
                "action": record.action.id,
            }
        return {
            "assignees": await _assignees(service, repo, number),
            "requested": requested,
        }

    @r.delete("/prs/{repo:path}/{number:int}/assignees/{login}")
    async def unassign(
        request: Request,
        repo: str,
        number: int,
        login: str,
        role: PrRole = Query(default="reviewer"),
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Take someone off the PR in ``role``: maintainers take anyone off, the PR's
        owners its reviewers, and everyone themselves. A review requested on GitHub
        stays requested there."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        if (
            login.lower() != user.login.lower()
            and not (await access_of(service, user, repo)).can(Grant.PR_ASSIGN)
            and not (
                role == "reviewer"
                and holds(
                    await service.store.list_assignees(repo, number),
                    user.login,
                    "owner",
                )
            )
        ):
            raise HTTPException(
                403, f"only maintainers of {repo} take others off a PR's {role}s"
            )
        await service.store.remove_assignee(repo, number, login, role)
        return {"assignees": await _assignees(service, repo, number)}

    @r.get("/repos/{repo:path}/usage")
    async def usage(
        request: Request,
        repo: str,
        days: int = Query(default=30, ge=1, le=365),
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """What agents spent on the repository in the last ``days``, per person whose
        request they worked for (``login`` null for the service's own work, such as
        scans). Maintainers see everyone; others see the total and their own row."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        since = service.clock.now() - timedelta(days=days)
        runs = await service.store.list_agent_runs(USAGE_RUNS, repo=repo, since=since)
        people: dict[str | None, dict[str, Any]] = {}
        total = _usage_row(None)
        for run in runs:
            who = await service.ledger.whose(run) or run.account
            _add_usage(total, run)
            key = who.lower() if who else None
            row = people.setdefault(key, _usage_row(who))
            _add_usage(row, run)
        everyone = (await access_of(service, user, repo)).can(Grant.SEE_USAGE)
        rows = sorted(
            people.values(),
            key=lambda r_: -(r_["input_tokens"] + r_["output_tokens"]),
        )
        if not everyone:
            rows = [
                r_ for r_ in rows if (r_["login"] or "").lower() == user.login.lower()
            ]
        return {
            "days": days,
            "since": since.isoformat(),
            "complete": len(runs) < USAGE_RUNS,
            "everyone": everyone,
            "total": total,
            "people": rows,
        }

    @r.get("/agents/usage")
    async def agents_usage(
        request: Request,
        days: int = Query(default=7, ge=1, le=365),
        fresh: bool = False,
        mine: bool = False,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Each agent installed and turned on here: its tokens in the last ``days``, and
        what its CLI says is left of its account's limits (``fresh`` asks the CLI
        again). Tokens count the runs in
        repositories the user may view; operators and the owner of the service's
        repository see every run, also those outside any repository. ``mine``
        counts only the runs on the user's own agent accounts, and reads their own
        accounts' limits."""
        service = service_of(request)
        since = service.clock.now() - timedelta(days=days)
        runs = await service.store.list_agent_runs(USAGE_RUNS, since=since)
        everything = (
            user.login in service.settings.operators
            or (await shows_owner(service, user.login)).allowed
        )
        visible: dict[str, bool] = {}
        rows: dict[str, dict[str, Any]] = {}
        acct_rows: dict[tuple[str, str], dict[str, Any]] = {}
        me = user.login.lower()
        for run in runs:
            if mine:
                if run.account != me:
                    continue
            elif not everything:
                if run.repo is None:
                    continue
                if run.repo not in visible:
                    visible[run.repo] = await may_view(service, user, run.repo)
                if not visible[run.repo]:
                    continue
            _add_usage(rows.setdefault(run.runtime, _usage_row(None)), run)
            if not mine and run.account is None:
                acct_id = run.service_account or DEFAULT_SERVICE_ACCOUNT
                _add_usage(
                    acct_rows.setdefault((run.runtime, acct_id), _usage_row(None)), run
                )
        known = getattr(service.a.agents, "runtimes", None) or {}
        names = sorted(n for n in set(known) | set(rows) if service.agent_ready(n))

        _, legacy = await service.settings_text()
        cfg_agents = effective_agents(service.service_config, legacy)
        router = service.a.agents
        breaker_fn = getattr(router, "breaker_info", None)
        active_fn = getattr(router, "active_service_account", None)
        now = service.clock.now()

        async def quota(name: str) -> Any:
            if not mine:
                return await service.agent_quota(name, fresh=fresh)
            if await service.signed_in(name, me) is not True:
                return None
            return await service.agent_quota(name, fresh=fresh, account=me)

        async def pool_accounts(name: str) -> list[dict[str, Any]]:
            if mine:
                return []
            cfg = cfg_agents.get(name)
            if cfg is None:
                return []
            slots = effective_service_accounts(cfg)
            if len(slots) <= 1 and (
                not slots or slots[0].id == DEFAULT_SERVICE_ACCOUNT
            ):
                return []
            active_id = active_fn(name) if callable(active_fn) else None

            async def one(priority: int, slot: Any) -> dict[str, Any]:
                login_acct = service_account_key(slot.id)
                q = (
                    None
                    if slot.provider
                    else await service.agent_quota(
                        name, fresh=fresh, account=login_acct
                    )
                )
                br = breaker_fn(name, slot.id) if callable(breaker_fn) else None
                min_rem = (
                    slot.min_remaining
                    if slot.min_remaining is not None
                    else cfg.account_min_remaining
                )
                below = (
                    quota_below_reserve(q, min_rem, now, model=slot.model or cfg.model)
                    if not slot.provider
                    else None
                )
                return {
                    **acct_rows.get((name, slot.id), _usage_row(None)),
                    "id": slot.id,
                    "priority": priority,
                    "label": slot.label,
                    "enabled": slot.enabled,
                    "is_default": slot.id == DEFAULT_SERVICE_ACCOUNT,
                    "provider": slot.provider,
                    "active": active_id == slot.id,
                    "min_remaining": min_rem,
                    "below_reserve": below,
                    "breaker": (
                        {
                            "open_until": br.open_until.isoformat(),
                            "reason": br.reason,
                        }
                        if br is not None and br.open_until is not None
                        else None
                    ),
                    "quota": q.model_dump(mode="json") if q else None,
                }

            return list(
                await asyncio.gather(*(one(i, s) for i, s in enumerate(slots, start=1)))
            )

        quotas, pools = await asyncio.gather(
            asyncio.gather(*(quota(n) for n in names)),
            asyncio.gather(*(pool_accounts(n) for n in names)),
        )
        return {
            "days": days,
            "since": since.isoformat(),
            "complete": len(runs) < USAGE_RUNS,
            "everything": everything and not mine,
            "mine": mine,
            "agents": [
                {
                    **rows.get(name, _usage_row(None)),
                    "name": name,
                    "ready": service.agent_ready(name),
                    "quota": q.model_dump(mode="json") if q else None,
                    "accounts": accs,
                    "account_strategy": cfg_agents[name].account_strategy
                    if name in cfg_agents
                    else "priority",
                }
                for name, q, accs in zip(names, quotas, pools, strict=True)
            ],
        }

    @r.get("/people/usage")
    async def people_usage(
        request: Request,
        days: int = Query(default=30, ge=1, le=365),
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Each person's agent tokens in the last ``days`` (``_usage_row``): what the
        work they asked for, or started on the dashboard or in a conversation
        (``TokenLedger.whose``), used on the service's agent accounts and model APIs
        (``service``, which their token limit counts) apart from their own accounts
        (``own``), with their limit and what they used of it in the last day, week,
        and month. The owner of the service and operators see everyone and the
        service's own work nobody asked for (``background``); others, themselves."""
        service = service_of(request)
        since = service.clock.now() - timedelta(days=days)
        runs = await service.store.list_agent_runs(USAGE_RUNS, since=since)
        gate = await shows_owner(service, user.login)
        everything = (
            gate.allowed
            or user.login in service.settings.operators
            or service.access.is_admin(user.login)
        )
        me = user.login.lower()
        people: dict[str, dict[str, Any]] = {}
        background = _usage_row(None)
        for run in runs:
            login = await service.ledger.whose(run) or run.account
            if not login:
                _add_usage(background, run)
                continue
            if not everything and login.lower() != me:
                continue
            row = people.setdefault(
                login.lower(),
                {
                    "login": login,
                    "service": _usage_row(login),
                    "own": _usage_row(login),
                },
            )
            _add_usage(row["own" if run.account else "service"], run)
        if me not in people:
            people[me] = {
                "login": user.login,
                "service": _usage_row(user.login),
                "own": _usage_row(user.login),
            }
        limits = service.service_config.token_limits
        out = []
        for key, row in sorted(
            people.items(),
            key=lambda kv: (
                -(kv[1]["service"]["input_tokens"] + kv[1]["service"]["output_tokens"])
            ),
        ):
            limit = limits.for_login(row["login"])
            out.append(
                {
                    **row,
                    "limit": limit.model_dump(mode="json"),
                    "limit_own": any(k.lower() == key for k in limits.people),
                    "used": await service.ledger.used(row["login"]),
                }
            )
        return {
            "days": days,
            "since": since.isoformat(),
            "complete": len(runs) < USAGE_RUNS,
            "everything": everything,
            "can_manage": gate.allowed,
            "limits": limits.model_dump(mode="json"),
            "people": out,
            "background": background if everything else None,
        }

    @r.get("/repos/{repo:path}/assignable")
    async def assignable(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Whether the user assigns reviewers in the repository, and the people to
        suggest: its People record's members, with their roles, then the logins
        assigned or claiming there before."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        people: list[dict[str, Any]] = []
        seen: set[str] = set()
        loaded = await service.governance.load(repo)
        if loaded.stored and not loaded.error:
            roles = {r.id: r.name for r in loaded.governance.roles}
            for m in loaded.governance.members:
                if m.login.lower() in seen:
                    continue
                seen.add(m.login.lower())
                people.append(
                    {
                        "login": m.login,
                        "role": roles.get(m.role, m.role),
                        "areas": m.areas,
                    }
                )
        for a in await service.store.list_assignees(repo):
            if a.login.lower() not in seen:
                seen.add(a.login.lower())
                people.append({"login": a.login, "role": None, "areas": []})
        return {
            "can_assign": (await access_of(service, user, repo)).can(Grant.PR_ASSIGN),
            "people": people,
        }

    @r.post("/prs/{repo:path}/{number:int}/merge")
    async def arm(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        profile = await service.profiles.active(repo)
        pr = await service.a.actuator_reader.get_pr(repo, number)
        if profile is None or pr is None or not profile.merge.enabled:
            raise HTTPException(409, "merge scheduling is off for this repository")
        # Scheduling approves the steps the schedule takes, the merge among them.
        await require_grant(
            service, user, repo, Grant.MERGE_SCHEDULE, "schedule merges"
        )
        perm = await service.a.actuator_reader.get_permission(repo, user.login)
        who = profile.merge.arming.who
        if who != "codeowners" and not perm.at_least(Permission(who)):
            raise HTTPException(
                403,
                f"scheduling a merge in {repo} needs GitHub {who} access "
                f"(you currently have {perm})",
            )
        now = service.clock.now()
        arm_ = MergeArm(
            repo=repo,
            number=number,
            sha=pr.head_sha,
            armed_by=user.login,
            armed_at=now,
            armer_permission=perm,
            position=next_position(await service.store.list_arms(repo), now),
        )
        await service.store.save_arm(arm_)
        await service.bus.publish(
            Event(
                kind=EventKind.MERGE_ARMED,
                repo=repo,
                number=number,
                sha=pr.head_sha,
                payload={"by": user.login, "armed_at": now.isoformat()},
            )
        )
        return arm_.model_dump(mode="json")

    @r.delete("/prs/{repo:path}/{number:int}/merge")
    async def disarm(
        request: Request,
        repo: str,
        number: int,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_grant(
            service, user, repo, Grant.MERGE_SCHEDULE, "unschedule merges"
        )
        arm_ = await service.store.get_arm(repo, number)
        await service.store.delete_arm(repo, number)
        if arm_ is not None:
            await service.store.set_state(skip_key(repo, number), arm_.sha)
        await service.bus.publish(
            Event(
                kind=EventKind.MERGE_DISARMED,
                repo=repo,
                number=number,
                payload={"by": user.login},
            )
        )
        return {"armed": False}

    @r.post("/prs/{repo:path}/{number:int}/review")
    async def request_review(
        request: Request,
        repo: str,
        number: int,
        body: ReviewBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        return await _request_review(
            service,
            user,
            repo,
            number,
            body.agent if body else None,
            full=bool(body and body.full),
            reproduce=bool(body and body.reproduce),
            fresh=bool(body and body.fresh),
        )

    @r.post("/prs/{repo:path}/{number:int}/fix")
    async def request_fix(
        request: Request,
        repo: str,
        number: int,
        body: FixBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Have an agent fix the review's findings, or make the change ``request``
        says; the result is a diff that the maintainer opens as a PR into this PR's
        branch, or pushes onto it, as themselves."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_grant(service, user, repo, Grant.FIX, "have agents fix PRs")
        if body.request.strip():
            event = await start_change(
                service, user.login, repo, number, body.request, agent=body.agent
            )
            return {"repo": repo, "number": number, "event": event, "review": None}
        review = body.review
        if review is None:
            latest = await service.store.list_actions(
                repo=repo, kinds=[ActionKind.REVIEW_POST], limit=500
            )
            mine = [
                r
                for r in latest
                if r.action.number == number and r.action.payload.get("result")
            ]
            if not mine:
                raise HTTPException(409, "this PR has no review to fix yet")
            review = max(mine, key=lambda r: r.action.created_at).action.id
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={
                "command": "fix",
                "by": user.login,
                "review": review,
                "findings": body.findings,
                **({"agent": body.agent} if body.agent else {}),
                **({"note": body.note} if body.note else {}),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"repo": repo, "number": number, "event": event.id, "review": review}

    @r.post("/prs/{repo:path}/{number:int}/ci-diagnose")
    async def request_ci_diagnosis(
        request: Request,
        repo: str,
        number: int,
        body: CiJobsBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Have the CI doctor explain the PR's failing CI (``playbooks/ci_doctor.py``):
        the first look at each failed job, then the root cause of what really fails.
        Nothing diagnoses a PR's CI unless someone asks, or it is scheduled to merge."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_grant(service, user, repo, Grant.FIX, "have agents look into CI")
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        pr = await service.a.forge.get_pr(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(409, f"{repo}#{number} is not open")
        failing = {c.name for c in failing_checks(pr, profile)}
        if not failing:
            view = ci_view(pr, profile.label_for("ci_gate"), profile.ci.start)
            raise HTTPException(
                409,
                f"CI has not run: the {view.label!r} label is missing"
                if view.state == "gated"
                else "no CI job failed at this PR's head",
            )
        jobs = _chosen_jobs(body.jobs if body else [], failing)
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={
                "command": "ci_diagnose",
                "by": user.login,
                **({"jobs": jobs} if jobs else {}),
            },
        )
        await service.bus.publish(event)
        return {"event": event.id}

    @r.post("/prs/{repo:path}/{number:int}/fix-ci")
    async def request_ci_fix(
        request: Request,
        repo: str,
        number: int,
        body: FixCiBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Have an agent fix the PR's failing CI (``playbooks/fix_ci.py``); the result
        is a diff the person pushes as themselves. With ``lab``, the press also
        approves a session on that test machine, where the agent tests its fix: it is
        submitted as a ``lab.reproduce`` drafted for them and approved at once, so the
        repository's rule still decides (``off`` refuses it) and every command passes
        the machine's checks."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_grant(service, user, repo, Grant.FIX, "have agents fix CI")
        pr = await service.a.forge.get_pr(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(409, f"{repo}#{number} is not open")
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        failed = failing_checks(pr, profile)
        if not failed:
            raise HTTPException(409, "no CI job failed at this PR's head")
        chosen = _chosen_jobs(body.jobs, {c.name for c in failed})
        if chosen:
            failed = [c for c in failed if c.name in chosen]
        session: dict[str, Any] | None = None
        if body.lab:
            machine = service.machines.get(body.lab)
            binding = profile.labs.get(body.lab) if profile else None
            why = unusable(repo, body.lab, machine, binding, user.login)
            if not why:
                refused = await machine_refusal(service, user, repo, body.lab, pr)
                if refused:
                    raise HTTPException(403, refused)
            if why or machine is None:
                raise HTTPException(
                    409, why or f"there is no test machine {body.lab!r}"
                )
            names = ", ".join(sorted({c.name for c in failed}))
            record = await _run_now(
                service,
                user,
                make_action(
                    ActionKind.LAB_REPRODUCE,
                    repo,
                    LabReproducePayload(
                        lab=body.lab,
                        summary=f"Fix the failing CI of #{number} and test the fix",
                        steps=[
                            f"Read why these jobs fail: {names}",
                            "Fix the cause in the PR's code",
                            "Copy the fix to the machine and run the failing jobs' "
                            "steps there until they pass",
                        ],
                        needs_gpu=body.gpu,
                        timeout_seconds=time_limit(machine, binding),
                        sides=["head"],
                        requested_by=user.login,
                    ),
                    number=number,
                    head_sha=pr.head_sha,
                    discriminator=f"{FIX_CI_SESSION}{new_id('req')}",
                    rationale=f"{user.login} asked for a fix of the failing CI, "
                    f"tested on {body.lab}",
                    draft_for=user.login,
                    provenance=Provenance(requested_by=user.login),
                ),
            )
            session = {
                "action": record.action.id,
                "status": record.status,
                "reason": record.error
                or (record.decision.reason if record.decision else None),
            }
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={
                "command": "fix_ci",
                "by": user.login,
                **({"jobs": chosen} if chosen else {}),
                **({"agent": body.agent} if body.agent else {}),
                **({"note": body.note} if body.note else {}),
                **(
                    {"lab": body.lab, "lab_action": session["action"]}
                    if session
                    else {}
                ),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"repo": repo, "number": number, "event": event.id, "session": session}

    @r.post("/prs/{repo:path}/{number:int}/lab")
    async def lab(
        request: Request,
        repo: str,
        number: int,
        body: LabBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        if body.lab:
            pr = await service.store.get_snapshot(repo, number)
            refused = await machine_refusal(service, user, repo, body.lab, pr)
            if refused:
                raise HTTPException(403, refused)
        else:
            await require_grant(
                service,
                user,
                repo,
                Grant.USE_MACHINES,
                "use the service's test machines",
            )
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={
                "command": "lab_test",
                "lab": body.lab,
                "template": body.template,
                "args": body.args,
                "by": user.login,
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"event": event.id}

    # -- proposals -------------------------------------------------------------------------

    @r.get("/proposals")
    async def proposals(
        request: Request,
        state: ProposalState | None = ProposalState.PENDING,
        repo: str | None = None,
        kind: ActionKind | None = None,
        summary: bool = False,
        user: User = Depends(current_user),
    ) -> Response:
        service = service_of(request)
        visible = set(await visible_repos(service, user))
        key = (
            "proposals",
            user.login.lower(),
            state.value if state is not None else None,
            repo,
            kind.value if kind is not None else None,
            summary,
            tuple(sorted(visible)),
        )

        async def compute() -> list[dict[str, Any]]:
            code_repo = service.settings.code_repo
            code_visible: bool | None = None
            code_allowed: bool | None = None
            maintains: dict[str, bool] = {}
            others: dict[str, bool] = {}
            pub_langs: dict[str, str] = {}
            from .translate import normalize_lang_code

            # The PRs the user owns, per repository: they change others' drafts there.
            owned: dict[str, set[int]] = {}
            snapshots: dict[tuple[str, int], PrSnapshot | None] = {}
            me = user.login.lower()
            listed = await service.store.list_proposals(state, repo)
            if not listed:
                return []
            relevant = [p for p in listed if p.repo in visible or p.repo == code_repo]
            actions_by_id = await service.store.get_actions_many(
                [p.action_id for p in relevant],
                payload=[] if summary else None,
            )
            out = []
            for p in relevant:
                record = actions_by_id.get(p.action_id)
                if p.repo not in visible:
                    if p.repo != code_repo:
                        continue
                    if record is None or record.action.kind != ActionKind.CODE_UPDATE:
                        continue
                    if code_visible is None:
                        perm = await permission(service, user, code_repo)
                        code_visible = (
                            perm.at_least(Permission.READ)
                            or user.login in service.settings.operators
                        )
                    if not code_visible:
                        continue
                if kind is not None and (record is None or record.action.kind != kind):
                    continue
                if record is not None and record.action.kind == ActionKind.CODE_UPDATE:
                    if code_allowed is None:
                        code_allowed = (await shows_owner(service, user.login)).allowed
                    can_decide = can_edit = code_allowed
                else:
                    if p.repo not in maintains:
                        maintains[p.repo] = (
                            await access_of(service, user, p.repo)
                        ).can(Grant.DECIDE_OTHERS)
                    can_decide = await may_decide(
                        service, user, p, record, maintainer=maintains[p.repo]
                    )
                    if p.repo not in owned:
                        owned[p.repo] = {
                            a.number
                            for a in await service.store.list_assignees(p.repo)
                            if a.role == "owner" and a.login.lower() == me
                        }
                    can_edit = can_decide or (
                        record is not None and record.action.number in owned[p.repo]
                    )
                    if not (can_decide or can_edit):
                        # Others' drafts only for who may see others' work there.
                        if p.repo not in others:
                            others[p.repo] = (
                                await access_of(service, user, p.repo)
                            ).can(Grant.SEE_OTHERS_WORK)
                        if not others[p.repo]:
                            continue
                waits = bool(can_decide) and waits_on(p, record, user.login)
                if summary:
                    out.append(
                        {
                            "id": p.id,
                            "action_id": p.action_id,
                            "repo": p.repo,
                            "state": p.state.value,
                            "created_at": p.created_at.isoformat(),
                            "requester": proposal_requester(p, record),
                            "can_decide": can_decide,
                            "waits_on_me": waits,
                            "can_edit": can_edit,
                        }
                    )
                    continue
                if p.repo not in pub_langs:
                    prof = await service.profiles.active(p.repo)
                    pub_langs[p.repo] = normalize_lang_code(
                        prof.languages.public if prof else "en"
                    )
                out.append(
                    {
                        **p.model_dump(mode="json"),
                        "action": record.model_dump(mode="json") if record else None,
                        "requester": proposal_requester(p, record),
                        "can_decide": can_decide,
                        "waits_on_me": waits,
                        "can_edit": can_edit,
                        "public_language": pub_langs[p.repo],
                        "can_push": await _can_push(service, user, record)
                        if record is not None
                        and record.action.kind == ActionKind.PR_FIX
                        else None,
                        "thread": await _thread_context(service, record, snapshots)
                        if record is not None
                        and record.action.kind == ActionKind.THREAD_REPLY
                        else None,
                    }
                )
            return out

        return await request.app.state.recent.json(key, compute)

    @r.post("/proposals/{proposal_id}/approve")
    async def approve(
        request: Request,
        proposal_id: str,
        body: ApproveBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        proposal = await service.store.get_proposal(proposal_id)
        if proposal is None:
            raise HTTPException(404, "unknown proposal")
        await require_decide(service, user, proposal)
        if body.as_me and not await service.can_post_as(user.login):
            raise HTTPException(
                409, "sign in again with GitHub so the service can post as you"
            )
        effective_payload = body.payload
        if body.post_language is not None:
            record = await service.store.get_action(proposal.action_id)
            if record is not None:
                from .translate import prepare_post_language_payload

                effective_payload = await prepare_post_language_payload(
                    service, user, record, effective_payload, body.post_language
                )
        try:
            proposal = await service.pipeline.approve(
                proposal_id,
                user.login,
                effective_payload,
                post_as=user.login if body.as_me else None,
            )
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return proposal.model_dump(mode="json")

    @r.post("/proposals/{proposal_id}/edit")
    async def save_edits(
        request: Request,
        proposal_id: str,
        body: EditBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Save edits to a pending draft without posting it."""
        service = service_of(request)
        proposal = await service.store.get_proposal(proposal_id)
        if proposal is None:
            raise HTTPException(404, "unknown proposal")
        await require_edit(service, user, proposal)
        try:
            proposal = await service.pipeline.save_edits(
                proposal_id, user.login, body.payload
            )
        except ValueError as e:  # a stale proposal, or a payload that does not fit
            raise HTTPException(409, str(e)) from e
        record = await service.store.get_action(proposal.action_id)
        return {
            **proposal.model_dump(mode="json"),
            "action": record.model_dump(mode="json") if record else None,
        }

    @r.post("/proposals/{proposal_id}/findings")
    async def filter_proposal_findings(
        request: Request,
        proposal_id: str,
        body: FilterFindingsBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Filter structured findings on a pending ``review.post`` draft and
        re-render its body, inline comments, and recommendation."""
        service = service_of(request)
        proposal = await service.store.get_proposal(proposal_id)
        if proposal is None:
            raise HTTPException(404, "unknown proposal")
        await require_edit(service, user, proposal)
        record = await service.store.get_action(proposal.action_id)
        if record is None or record.action.kind != ActionKind.REVIEW_POST:
            raise HTTPException(409, "finding filtering applies only to review drafts")
        payload = dict(record.action.payload)
        raw_result = payload.get("result")
        if not isinstance(raw_result, dict):
            raise HTTPException(409, "this draft has no structured findings to filter")
        profile = await service.profiles.active(record.action.repo)
        if profile is None:
            raise HTTPException(409, "repository has no active profile")
        pr = None
        if record.action.number is not None:
            pr = await service.store.get_snapshot(
                record.action.repo, record.action.number
            )
            if pr is None:
                try:
                    pr = await service.a.forge.get_pr(
                        record.action.repo, record.action.number
                    )
                except Exception:
                    pr = None
        diff_paths = set(pr.paths) if pr is not None else None
        ranges = None
        if pr is not None:
            try:
                diff_text = await _pr_diff_text(service, pr)
                if diff_text and len(diff_text) < MAX_DIFF:
                    ranges = commentable(diff_text)
            except Exception:
                ranges = None
        keep_ids = {str(fid).strip() for fid in body.keep_ids if str(fid).strip()}
        if payload.get("kind") == "followup":
            parsed_fu = FollowupResult.model_validate(raw_result)
            blocking_prior_ids: set[str] | None = None
            if record.action.number is not None:
                prior_records = await service.store.list_review_records(
                    record.action.repo, record.action.number
                )
                sev_map: dict[str, str] = {}
                for rec in prior_records:
                    if not isinstance(rec.result, dict):
                        continue
                    for item in (rec.result.get("findings") or []) + (
                        rec.result.get("new_findings") or []
                    ):
                        if (
                            isinstance(item, dict)
                            and item.get("id")
                            and item.get("severity")
                        ):
                            sev_map[str(item["id"])] = str(item["severity"])
                if sev_map:
                    blocking_prior_ids = {
                        fid
                        for fid, sev in sev_map.items()
                        if sev in ("critical", "major")
                    }
            filtered_fu = filter_followup_findings(
                parsed_fu,
                keep_ids,
                profile,
                blocking_prior_ids=blocking_prior_ids,
            )
            previous_sha = raw_result.get("previous_sha")
            rendered = render_followup(
                filtered_fu,
                record.action.head_sha or "",
                str(previous_sha) if previous_sha else None,
                profile,
                diff_paths=diff_paths if pr is not None else None,
                ranges=ranges,
            )
            new_result = {
                **filtered_fu.model_dump(mode="json"),
                **({"previous_sha": previous_sha} if previous_sha else {}),
            }
            rec_label = filtered_fu.recommendation
        else:
            parsed_rev = ReviewResult.model_validate(raw_result)
            filtered_rev = filter_review_findings(parsed_rev, keep_ids, profile)
            stored_own = payload.get("own_format")
            if isinstance(stored_own, bool):
                own_format = stored_own
            else:
                # Backward-compatible inference for drafts saved before ``own_format``
                # was persisted: skill-owned sections may have keys that happen to be a
                # subset of ``profile.review.template`` (e.g. Summary + Findings).
                orig_body = str(payload.get("body") or "")
                template_set = set(profile.review.template)
                own_format = bool(filtered_rev.sections) and (
                    not set(filtered_rev.sections).issubset(template_set)
                    or any(
                        f"### {sec}" not in orig_body for sec in profile.review.template
                    )
                )
            rendered = render_review(
                filtered_rev,
                profile,
                diff_paths,
                own_format=own_format,
                ranges=ranges,
            )
            new_result = filtered_rev.model_dump(mode="json")
            rec_label = filtered_rev.recommendation
        new_payload = {
            **payload,
            "body": rendered.body,
            "comments": [c.model_dump(mode="json") for c in rendered.comments],
            "recommendation": rec_label,
            "result": new_result,
            **({"own_format": own_format} if payload.get("kind") != "followup" else {}),
        }
        try:
            proposal = await service.pipeline.save_edits(
                proposal_id, user.login, new_payload
            )
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        from .translate import schedule_pretranslate_stored_action

        await schedule_pretranslate_stored_action(
            service, proposal.action_id, requested_by=user.login
        )
        updated = await service.store.get_action(proposal.action_id)
        return {
            **proposal.model_dump(mode="json"),
            "action": updated.model_dump(mode="json") if updated else None,
        }

    @r.post("/proposals/{proposal_id}/reject")
    async def reject(
        request: Request,
        proposal_id: str,
        body: RejectBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        proposal = await service.store.get_proposal(proposal_id)
        if proposal is None:
            raise HTTPException(404, "unknown proposal")
        await require_decide(service, user, proposal)
        try:
            proposal = await service.pipeline.reject(
                proposal_id, user.login, body.reason if body else ""
            )
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return proposal.model_dump(mode="json")

    @r.post("/proposals/{proposal_id}/reopen")
    async def reopen_proposal(
        request: Request,
        proposal_id: str,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Return a failed ``pr.fix`` proposal to pending so a maintainer can
        change how it is delivered, edit it, and approve it again."""
        service = service_of(request)
        proposal = await service.store.get_proposal(proposal_id)
        if proposal is None:
            raise HTTPException(404, "unknown proposal")
        await require_decide(service, user, proposal)
        try:
            proposal = await service.pipeline.reopen(proposal_id, user.login)
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        record = await service.store.get_action(proposal.action_id)
        return {
            **proposal.model_dump(mode="json"),
            "action": record.model_dump(mode="json") if record else None,
        }

    # -- the service's own code ---------------------------------------------------------

    @r.get("/service/logs")
    async def service_logs(
        request: Request,
        lines: int = Query(default=300, ge=1, le=5000),
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """The end of the log ``am start`` keeps (``<data>/logs/service.log``), for
        the owner of the service's repository; anything that looks like a
        credential is removed."""
        service = service_of(request)
        gate = await shows_owner(service, user.login)
        if not gate.allowed:
            raise HTTPException(403, gate.reason)
        path = Path(request.app.state.log_path)
        if not path.exists():
            return {"path": str(path), "lines": [], "kept": False}
        with path.open(encoding="utf-8", errors="replace") as f:
            last = [line.rstrip("\n") for line in deque(f, maxlen=lines)]
        return {
            "path": str(path),
            "lines": [redact_secrets(line)[0] for line in last],
            "kept": True,
        }

    @r.get("/service")
    async def service_status(
        request: Request,
        refresh: bool = False,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        repo = service.settings.code_repo
        if repo is None:
            return {"code_repo": None}
        perm = await permission(service, user, repo)
        if not (
            perm.at_least(Permission.READ) or user.login in service.settings.operators
        ):
            raise HTTPException(
                403, f"you need access to {repo} to see the service's code"
            )
        owner = await shows_owner(service, user.login)
        allowed, reason = owner.allowed, "" if owner.allowed else owner.reason
        if refresh:
            service.forget_views("service_prs")
        status = (
            await service.a.updater.status(refresh=refresh)
            if service.a.updater
            else None
        )

        def _service_pr(pr: PrSnapshot) -> dict[str, Any]:
            ci = service_pr_ci(pr)
            blocker = service_pr_merge_blocker(pr)
            return {
                "number": pr.number,
                "title": pr.title,
                "author": pr.author,
                "branch": pr.head_ref,
                "base": pr.base_ref,
                "url": pr.url,
                "head_sha": pr.head_sha,
                "mergeable": pr.mergeable,
                "conflicting": pr.mergeable == Mergeable.CONFLICTING,
                "ci_status": ci.status,
                "ci_failed": ci.failed,
                "ci_running": ci.running,
                "ready_to_merge": blocker is None,
                "merge_blocker": blocker,
                "self_improvement": pr.head_ref.startswith("am/self/")
                and pr.head_repo in (None, "", repo),
            }

        prs = [
            _service_pr(pr)
            # Short window shares reads across tabs without serving stale PR status
            # past expiry; ``code.pr``/``code.update``/``code.merge`` and ``refresh``
            # drop ``service_prs`` at once.
            for pr in await service.view_cached(
                ("service_prs", repo),
                lambda: service.a.forge.list_open_prs(repo),
                seconds=10,
                stale_seconds=0,
            )
        ]
        actions = await service.store.list_actions(
            repo=repo,
            kinds=[
                ActionKind.CODE_PR,
                ActionKind.CODE_UPDATE,
                ActionKind.CODE_MERGE,
                ActionKind.SERVICE_DEPLOY,
            ],
        )
        return {
            "code_repo": repo,
            "branch": service.settings.code_branch,
            "owner": service.settings.owner,
            "can_approve": allowed,
            "reason": reason,
            "status": status.model_dump(mode="json") if status else None,
            "prs": prs,
            "history": [
                {
                    "kind": a.action.kind,
                    "status": a.status,
                    "summary": a.action.rationale,
                    "result": a.external_ref,
                    "error": a.error,
                    "at": a.updated_at.isoformat(),
                }
                for a in actions[:20]
            ],
        }

    @r.post("/service/prs/{number}/merge-base")
    async def merge_service_pr_base(
        request: Request,
        number: int,
        body: MergeBaseBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Bring the base branch into a self-improvement PR on ``code_repo``, approved
        by its owner: without conflicts the forge updates the branch at once (waiting
        for it up to ``OUTCOME_WAIT_SECONDS``); with conflicts — reported up front,
        or when the forge refuses the update for a merge conflict — an agent resolves
        them and drafts a ``code.update`` proposal."""
        service = service_of(request)
        allowed, reason = await code_maintainer(service, user)
        if not allowed:
            raise HTTPException(403, reason)
        repo = service.settings.code_repo
        assert repo is not None
        pr = await service.a.forge.get_pr(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(404, f"{repo}#{number} is not an open PR")
        if not pr.head_ref.startswith("am/self/") or pr.head_repo not in (
            None,
            "",
            repo,
        ):
            raise HTTPException(409, f"{repo}#{number} is not a self-improvement PR")
        if pr.mergeable != Mergeable.CONFLICTING:
            action = make_action(
                ActionKind.CODE_UPDATE,
                repo,
                CodeUpdatePayload(base_ref=pr.base_ref, approved_by=user.login),
                number=number,
                head_sha=pr.head_sha,
                discriminator=f"merge-base:{new_id('req')}",
                rationale=f"{user.login} updated {repo}#{number} with {pr.base_ref}",
                provenance=Provenance(requested_by=user.login),
            )
            record = await _run_now(service, user, action)
            record = await _outcome(service, record)
            if not _is_merge_conflict(record):
                return {
                    "run": "update",
                    "status": record.status,
                    "error": record.error,
                    "action": record.action.id,
                }
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={
                "command": "merge_base",
                "service_pr": True,
                "by": user.login,
                "agent": body.agent if body else None,
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"run": "resolve", "event": event.id}

    @r.post("/service/prs/{number}/fix-ci")
    async def fix_service_pr_ci(
        request: Request,
        number: int,
        body: ServiceFixCiBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Have an agent diagnose and fix failing CI checks on a self-improvement PR
        (``am/self/*``) on ``code_repo``, verify the fix with the service's checks,
        and draft a ``code.update`` proposal for the owner to review and push."""
        service = service_of(request)
        allowed, reason = await code_maintainer(service, user)
        if not allowed:
            raise HTTPException(403, reason)
        repo = service.settings.code_repo
        assert repo is not None
        pr = await service.a.forge.get_pr(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(404, f"{repo}#{number} is not an open PR")
        if not pr.head_ref.startswith("am/self/") or pr.head_repo not in (
            None,
            "",
            repo,
        ):
            raise HTTPException(409, f"{repo}#{number} is not a self-improvement PR")
        ci = service_pr_ci(pr)
        if not ci.failed:
            raise HTTPException(409, "no CI job failed at this PR's head")
        chosen = _chosen_jobs(body.jobs if body else [], set(ci.failed))
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            payload={
                "command": "fix_ci",
                "service_pr": True,
                "by": user.login,
                **({"jobs": chosen} if chosen else {}),
                **({"agent": body.agent} if body and body.agent else {}),
                **({"note": body.note} if body and body.note else {}),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {
            "repo": repo,
            "number": number,
            "event": event.id,
            "failed": chosen or ci.failed,
        }

    @r.post("/service/prs/{number}/merge")
    async def merge_service_pr(
        request: Request, number: int, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        allowed, reason = await code_maintainer(service, user)
        if not allowed:
            raise HTTPException(403, reason)
        repo = service.settings.code_repo
        assert repo is not None
        pr = await service.a.forge.get_pr(repo, number)
        if pr is None or pr.state != PrState.OPEN:
            raise HTTPException(404, f"{repo}#{number} is not an open PR")
        blocker = service_pr_merge_blocker(pr)
        if blocker is not None:
            raise HTTPException(409, blocker)
        action = make_action(
            ActionKind.CODE_MERGE,
            repo,
            CodeMergePayload(number=number, approved_by=user.login),
            number=number,
            head_sha=pr.head_sha,
        )
        action.provenance.requested_by = user.login
        action.rationale = f"{user.login} approved merging {repo}#{number}"
        record = await service.pipeline.submit(action)
        return record.model_dump(mode="json")

    @r.post("/service/deploy")
    async def deploy(
        request: Request, body: DeployBody, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        allowed, reason = await code_maintainer(service, user)
        if not allowed:
            raise HTTPException(403, reason)
        if service.a.updater is None:
            raise HTTPException(
                409, "this service does not run from a git checkout it can update"
            )
        repo = service.settings.code_repo
        assert repo is not None
        action = make_action(
            ActionKind.SERVICE_DEPLOY,
            repo,
            ServiceDeployPayload(sha=body.sha, approved_by=user.login),
            discriminator=f"{body.sha}:{service.clock.now().timestamp()}",
        )
        action.provenance.requested_by = user.login
        action.rationale = f"{user.login} approved deploying {body.sha[:12]}"
        record = await service.pipeline.submit(action)
        return record.model_dump(mode="json")

    # -- agents' questions -------------------------------------------------------------

    @r.get("/questions")
    async def questions(
        request: Request,
        state: QuestionState | None = QuestionState.PENDING,
        repo: str | None = None,
        user: User = Depends(current_user),
    ) -> list[dict[str, Any]]:
        service = service_of(request)
        if repo:
            await require_view(service, user, repo)
        return [
            q.model_dump(mode="json")
            for q in await service.store.list_questions(state, repo)
            if await may_answer(service, user, q)
        ]

    @r.post("/questions/{question_id}/answer")
    async def answer_question(
        request: Request,
        question_id: str,
        body: AnswerBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        question = await service.store.get_question(question_id)
        if question is None:
            raise HTTPException(404, "unknown question")
        if not await may_answer(service, user, question):
            raise HTTPException(
                403,
                f"only maintainers of {question.repo} can answer this question"
                if question.repo
                else "only operators can answer questions outside a repository",
            )
        try:
            updated = await service.questions.answer(
                question_id,
                AgentAnswer(
                    allow=body.allow,
                    option_id=body.option_id,
                    answers=body.answers,
                    message=body.message,
                ),
                user.login,
            )
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        await service.store.add_audit(
            AuditEntry(
                kind="agent_question",
                repo=question.repo,
                number=question.pr,
                actor=user.login,
                summary=f"{'allowed' if updated.answer and updated.answer.allow else 'denied'}"
                f" {question.runtime}: {question.title}",
            )
        )
        return updated.model_dump(mode="json")

    # -- memory ----------------------------------------------------------------------------

    @r.get("/memory/changes")
    async def memory_changes(
        request: Request,
        state: MemoryChangeState | None = MemoryChangeState.OPEN,
        user: User = Depends(current_user),
    ) -> list[dict[str, Any]]:
        service = service_of(request)
        visible = set(await visible_repos(service, user))
        feishu_ok = await can_see_feishu(service, user)
        cache: dict[str, str | None] = {}
        return [
            {
                **c.model_dump(mode="json"),
                "profiles": await _profile_changes(service, c),
                "diffs": await _file_diffs(service, c, cache),
            }
            for c in await service.store.list_memory_changes(state)
            if set(c.repos) <= visible
            and c.repos
            and (feishu_ok or not any(is_feishu_memory_path(p) for p in c.files))
        ]

    @r.get("/memory/changes/{change_id}")
    async def memory_change(
        request: Request, change_id: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """One memory change in any state, for cards that outlive its approval."""
        service = service_of(request)
        change = await service.store.get_memory_change(change_id)
        if change is None:
            raise HTTPException(404, "no such memory change")
        if change.service:
            if not (await shows_owner(service, user.login)).allowed:
                raise HTTPException(404, "no such memory change")
        elif not change.repos or not set(change.repos) <= set(
            await visible_repos(service, user)
        ):
            raise HTTPException(404, "no such memory change")
        if any(is_feishu_memory_path(p) for p in change.files) and not (
            await can_see_feishu(
                service, user, change.repos[0] if change.repos else None
            )
        ):
            raise HTTPException(404, "no such memory change")
        return {
            **change.model_dump(mode="json"),
            "profiles": await _profile_changes(service, change),
            "diffs": await _file_diffs(service, change),
        }

    @r.post("/memory/changes/{change_id}/approve")
    async def approve_memory(
        request: Request, change_id: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        try:
            decisions, state = await _merge_memory(
                service.approve_memory_change(change_id, user.login)
            )
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        if not any(d.allowed for d in decisions):
            raise HTTPException(403, "; ".join(d.reason for d in decisions))
        return {
            "state": state,
            "decisions": [d.model_dump(mode="json") for d in decisions],
        }

    @r.post("/memory/changes/{change_id}/reject")
    async def reject_memory(
        request: Request,
        change_id: str,
        body: RejectBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        service = service_of(request)
        try:
            change = await service.reject_memory_change(
                change_id, user.login, body.reason if body else ""
            )
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return change.model_dump(mode="json")

    @r.get("/memory/tree")
    async def memory_tree(
        request: Request, prefix: str = "", user: User = Depends(current_user)
    ) -> list[str]:
        service = service_of(request)
        visible = set(await visible_repos(service, user))
        feishu_ok = await can_see_feishu(service, user)
        files = await service.a.memory.list_files(prefix)
        return [
            f
            for f in files
            if (
                (repos_of_path(f) and repos_of_path(f)[0] in visible)
                or f.startswith("global/")
                or f == "MEMORY.md"
            )
            and (feishu_ok or not is_feishu_memory_path(f))
        ]

    @r.get("/memory/file")
    async def memory_file(
        request: Request, path: str = Query(...), user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        owners = repos_of_path(path)
        if owners:
            await require_view(service, user, owners[0])
        elif not (
            path.startswith("global/")
            or path == "MEMORY.md"
            or user.login in service.settings.operators
        ):
            raise HTTPException(403, "only operators can read operator settings")
        if is_feishu_memory_path(path):
            await require_feishu_access(service, user, owners[0] if owners else None)
        text = await service.a.memory.read_text(path)
        if text is None:
            raise HTTPException(404, "no such file")
        return {"path": path, "text": text}

    # -- operations ----------------------------------------------------------------------

    @r.get("/ci")
    async def ci(
        request: Request, repo: str | None = None, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        repos_ = [repo] if repo else await visible_repos(service, user)
        if repo:
            await require_view(service, user, repo)
        since = service.clock.now() - timedelta(days=14)
        observations = [
            o
            for name in repos_
            for o in await service.store.list_ci_observations(name, since=since)
        ]
        by_job: dict[str, dict[str, int]] = {}
        for o in observations:
            row = by_job.setdefault(
                f"{o.repo}:{o.workflow}/{o.check_name}",
                {"flaky": 0, "infra": 0, "pr_caused": 0, "unknown": 0},
            )
            row[o.category] = row.get(o.category, 0) + 1
        return {
            "observations": [o.model_dump(mode="json") for o in observations[-200:]],
            "by_job": by_job,
        }

    @r.get("/branch-ci")
    async def branch_ci(
        request: Request,
        repo: str | None = None,
        refresh: bool = False,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Default-branch CI status (checks, failures, diagnoses, active jobs, and
        pending fix PR proposals) for each visible repository."""
        service = service_of(request)
        if repo:
            repo = _repo(repo)
            await require_view(service, user, repo)
            repos_ = [repo]
        else:
            repos_ = await visible_repos(service, user)
        can_push = await service.can_post_as(user.login)
        active_statuses = [JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING]
        all_jobs = await service.store.list_jobs(
            active_statuses,
            repo=repo,
            playbooks=["ci_doctor", "fix_ci"],
            limit=200,
        )
        branches: list[dict[str, Any]] = []
        for name in repos_:
            profile = await service.profiles.active(name)
            snap: BranchCiSnapshot | None = None
            raw = (
                None
                if refresh
                else await service.store.get_state(branch_ci_state_key(name))
            )
            if isinstance(raw, dict):
                try:
                    snap = BranchCiSnapshot.model_validate(raw)
                except Exception:
                    snap = None
            if snap is None:
                try:
                    snap = await service.poller.poll_branch_ci(name, profile=profile)
                except Exception as exc:
                    log.warning("branch CI read failed for %s: %s", name, exc)
                    snap = None
            if snap is None:
                continue
            obs = [
                o
                for o in await service.store.list_ci_observations(name, sha=snap.sha)
                if o.number is None
            ]
            reruns = branch_rerun_targets(snap.checks, profile)
            effective = await access_of(service, user, name)
            repo_jobs = [
                {
                    "id": j.id,
                    "playbook": j.playbook,
                    "status": j.status,
                    "created_at": j.created_at.isoformat(),
                }
                for j in all_jobs
                if j.repo == name
                and j.number is None
                and j.playbook in ("ci_doctor", "fix_ci")
            ]
            pending_props: list[dict[str, Any]] = []
            repo_pending = await service.store.list_proposals(
                ProposalState.PENDING, name
            )
            prop_actions = await service.store.get_actions_many(
                [prop.action_id for prop in repo_pending],
                payload=["title", "base_sha"],
            )
            for prop in repo_pending:
                rec = prop_actions.get(prop.action_id)
                if (
                    rec is not None
                    and rec.action.kind == ActionKind.PR_FIX
                    and rec.action.number is None
                ):
                    pending_props.append(
                        {
                            "id": prop.id,
                            "title": str(rec.action.payload.get("title") or ""),
                            "base_sha": str(rec.action.payload.get("base_sha") or ""),
                            "created_at": prop.created_at.isoformat(),
                        }
                    )
            branches.append(
                {
                    **snap.model_dump(mode="json"),
                    "commit_url": commit_web_url(name, snap.sha),
                    "rerunnable_runs": [r.model_dump(mode="json") for r in reruns],
                    "observations": [o.model_dump(mode="json") for o in obs],
                    "can_fix": effective.can(Grant.FIX),
                    "can_push": can_push,
                    "active_jobs": repo_jobs,
                    "pending_proposals": pending_props[:5],
                }
            )
        return {"branches": branches}

    @r.post("/repos/{repo:path}/branch-ci/rerun")
    async def rerun_branch_ci(
        request: Request,
        repo: str,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Rerun failed GitHub Actions workflow runs on the repository's default branch."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_grant(service, user, repo, Grant.FIX, "rerun default branch CI")
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        snap = await service.poller.poll_branch_ci(repo, profile=profile)
        if snap is None:
            raise HTTPException(409, f"could not read default branch commit for {repo}")
        targets = branch_rerun_targets(snap.checks, profile)
        if not targets:
            failed = branch_failing_checks(snap.checks, profile)
            if not failed:
                raise HTTPException(
                    409, f"no failed CI checks on {repo} ({snap.branch})"
                )
            raise HTTPException(
                409,
                f"failed checks on {snap.branch} have no rerunnable workflow run id",
            )
        actions_out: list[dict[str, Any]] = []
        for target in targets:
            record = await _run_now(
                service,
                user,
                make_action(
                    ActionKind.CI_RERUN_FAILED,
                    repo,
                    RerunPayload(
                        run_id=target.run_id,
                        workflow=target.workflow,
                        attempt=target.attempt,
                        requested=True,
                    ),
                    number=None,
                    head_sha=snap.sha,
                    discriminator=f"branch-rerun:{target.run_id}:{target.attempt or 0}:{new_id('req')[-6:]}",
                    rationale=f"{user.login} reran failed CI on {snap.branch}",
                    draft_for=user.login,
                    provenance=Provenance(requested_by=user.login),
                ),
            )
            actions_out.append(
                {
                    "id": record.action.id,
                    "kind": record.action.kind,
                    "run_id": target.run_id,
                    "status": record.status,
                    "error": record.error,
                }
            )
        return {
            "repo": repo,
            "branch": snap.branch,
            "sha": snap.sha,
            "actions": actions_out,
        }

    @r.post("/repos/{repo:path}/branch-ci/diagnose")
    async def diagnose_branch_ci(
        request: Request,
        repo: str,
        body: CiJobsBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Have the CI doctor classify and find the root cause of failing CI checks on
        the repository's default branch."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_grant(
            service, user, repo, Grant.FIX, "have agents diagnose default branch CI"
        )
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        snap = await service.poller.poll_branch_ci(repo, profile=profile)
        if snap is None:
            raise HTTPException(409, f"could not read default branch commit for {repo}")
        failing = {c.name for c in branch_failing_checks(snap.checks, profile)}
        if not failing:
            raise HTTPException(
                409, f"no CI job failed on {repo} ({snap.branch}) at {snap.sha[:8]}"
            )
        jobs = _chosen_jobs(body.jobs if body else [], failing)
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=None,
            sha=snap.sha,
            payload={
                "command": "branch_ci_diagnose",
                "by": user.login,
                **({"jobs": jobs} if jobs else {}),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"repo": repo, "branch": snap.branch, "sha": snap.sha, "event": event.id}

    @r.post("/repos/{repo:path}/branch-ci/fix")
    async def fix_branch_ci(
        request: Request,
        repo: str,
        body: BranchFixCiBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Have an agent fix failing CI on the repository's default branch (optionally
        testing on a lab machine) and draft a PR proposal pushed from the approving
        maintainer's personal fork."""
        service = service_of(request)
        repo = _repo(repo)
        await require_view(service, user, repo)
        await require_grant(
            service, user, repo, Grant.FIX, "have agents fix default branch CI"
        )
        profile = await service.profiles.active(repo)
        if profile is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        snap = await service.poller.poll_branch_ci(repo, profile=profile)
        if snap is None:
            raise HTTPException(409, f"could not read default branch commit for {repo}")
        failed = branch_failing_checks(snap.checks, profile)
        if not failed:
            raise HTTPException(
                409, f"no CI job failed on {repo} ({snap.branch}) at {snap.sha[:8]}"
            )
        b = body or BranchFixCiBody()
        chosen = _chosen_jobs(b.jobs, {c.name for c in failed})
        if chosen:
            failed = [c for c in failed if c.name in chosen]
        session: dict[str, Any] | None = None
        if b.lab:
            machine = service.machines.get(b.lab)
            binding = profile.labs.get(b.lab) if profile else None
            why = unusable(repo, b.lab, machine, binding, user.login)
            if not why:
                refused = await machine_refusal(service, user, repo, b.lab, None)
                if refused:
                    raise HTTPException(403, refused)
            if why or machine is None:
                raise HTTPException(409, why or f"there is no test machine {b.lab!r}")
            names = ", ".join(sorted({c.name for c in failed}))
            record = await _run_now(
                service,
                user,
                make_action(
                    ActionKind.LAB_REPRODUCE,
                    repo,
                    LabReproducePayload(
                        lab=b.lab,
                        summary=f"Fix failing CI on {snap.branch} ({snap.sha[:8]}) and test the fix",
                        steps=[
                            f"Read why these jobs fail on {snap.branch}: {names}",
                            "Fix the root cause on the checkout",
                            "Copy the fix to the machine and run the failing steps until they pass",
                        ],
                        needs_gpu=b.gpu,
                        timeout_seconds=time_limit(machine, binding),
                        sides=["head"],
                        requested_by=user.login,
                    ),
                    number=None,
                    head_sha=snap.sha,
                    discriminator=f"{FIX_CI_SESSION}branch:{new_id('req')}",
                    rationale=f"{user.login} asked for a fix of failing CI on {snap.branch}, tested on {b.lab}",
                    draft_for=user.login,
                    provenance=Provenance(requested_by=user.login),
                ),
            )
            session = {
                "action": record.action.id,
                "status": record.status,
                "reason": record.error
                or (record.decision.reason if record.decision else None),
            }
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=None,
            sha=snap.sha,
            payload={
                "command": "fix_branch_ci",
                "by": user.login,
                **({"jobs": chosen} if chosen else {}),
                **({"agent": b.agent} if b.agent else {}),
                **({"note": b.note} if b.note else {}),
                **({"draft": True} if b.draft else {}),
                **({"lab": b.lab, "lab_action": session["action"]} if session else {}),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {
            "repo": repo,
            "branch": snap.branch,
            "sha": snap.sha,
            "event": event.id,
            "session": session,
        }

    @r.get("/agents")
    async def agents(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        runs = await service.store.list_agent_runs(200)
        visible = set(await visible_repos(service, user))
        return {
            "health": [
                h.model_dump(mode="json") for h in await service.a.agents.health()
            ],
            "runs": [
                r_.model_dump(mode="json")
                for r_ in runs
                if r_.repo is None or r_.repo in visible
            ],
        }

    @r.get("/jobs")
    async def jobs(
        request: Request,
        status: JobStatus | None = None,
        user: User = Depends(current_user),
    ) -> list[dict[str, Any]]:
        service = service_of(request)
        visible = set(await visible_repos(service, user))
        return [
            j.model_dump(mode="json")
            for j in await service.store.list_jobs([status] if status else None)
            if j.repo is None or j.repo in visible
        ]

    @r.get("/audit")
    async def audit(
        request: Request, repo: str | None = None, user: User = Depends(current_user)
    ) -> list[dict[str, Any]]:
        service = service_of(request)
        visible = set(await visible_repos(service, user))
        if repo:
            await require_view(service, user, repo)
        # The audit log for who may see it there (design 2.7); entries outside any
        # repository for who may see it anywhere.
        allowed = {
            r
            for r in visible
            if (await access_of(service, user, r)).can(Grant.SEE_AUDIT)
        }
        if repo and repo not in allowed:
            raise HTTPException(403, f"your role in {repo} does not show its audit log")
        anywhere = bool(allowed) or (await shows_owner(service, user.login)).allowed
        return [
            a.model_dump(mode="json")
            for a in await service.store.list_audit(repo)
            if (a.repo is None and anywhere) or a.repo in allowed
        ]

    @r.post("/pause")
    async def pause(
        request: Request, body: PauseBody, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        if user.login not in service.settings.operators and not await visible_repos(
            service, user
        ):
            raise HTTPException(
                403, "only operators and maintainers can pause the service"
            )
        await service.pipeline.set_paused(True, user.login, None, body.reason)
        return {"paused": True}

    @r.post("/resume")
    async def resume(
        request: Request, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        if user.login not in service.settings.operators:
            raise HTTPException(403, "only operators can resume the whole service")
        await service.pipeline.set_paused(False, user.login, None)
        return {"paused": False}

    @r.get("/events")
    async def events(
        request: Request, user: User = Depends(current_user)
    ) -> StreamingResponse:
        service = service_of(request)
        visible = set(await visible_repos(service, user))

        async def stream() -> Any:
            yield "retry: 5000\n\n"
            async for event in service.bus.stream(service.closing):
                if await request.is_disconnected():
                    break
                if event is None:
                    # An event, not a comment, so the page can tell a stream that
                    # went quiet from one that died, and reconnect.
                    yield "event: ping\ndata: {}\n\n"
                    continue
                if event.repo is not None and event.repo not in visible:
                    continue
                data = {
                    "kind": event.kind,
                    "repo": event.repo,
                    "number": event.number,
                    "id": event.id,
                }
                if event.kind == EventKind.QUESTION_ASKED and (
                    event.repo is not None or user.login in service.settings.operators
                ):
                    data["title"] = event.payload.get("title")
                    data["asked_for"] = event.payload.get("asked_for")
                if event.kind == EventKind.JOB_PROGRESS:
                    data["job"] = event.payload.get("job")
                if event.kind in (EventKind.ACTION_EXECUTED, EventKind.ACTION_FAILED):
                    # The page that approved it says how it went (``ui/src/events.ts``).
                    data["action"] = {
                        key: event.payload.get(key)
                        for key in ("action_id", "kind", "status", "error")
                    }
                yield f"event: {event.kind}\ndata: {json.dumps(data)}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    return r


async def agreement_scores(service: Service, repo: str) -> dict[str, Any]:
    """For shadow labels and merges: whether a maintainer later did the same thing (design 5.8)."""
    shadow = await service.store.list_actions(
        repo=repo, statuses=[ActionStatus.SHADOWED], limit=2000
    )
    # Each PR's snapshot and the profile once, not once per shadowed action.
    prs: dict[int, PrSnapshot | None] = {}
    profile: RepoProfile | None = await service.profiles.active(repo)
    scores: dict[str, dict[str, int]] = {}
    for record in shadow:
        a = record.action
        row = scores.setdefault(str(a.kind), {"matched": 0, "total": 0, "unknown": 0})
        if a.number and a.number not in prs:
            prs[a.number] = await service.store.get_snapshot(repo, a.number)
        pr = prs.get(a.number) if a.number else None
        if pr is None:
            row["unknown"] += 1
            continue
        if a.kind in (ActionKind.LABEL_APPLY, ActionKind.LABEL_CI_GATE):
            wanted = [
                *(a.payload.get("labels") or []),
                *[
                    profile.label_for(r)
                    for r in a.payload.get("roles", [])
                    if profile and profile.label_for(r)
                ],
            ]
            row["total"] += 1
            row["matched"] += int(bool(wanted) and all(w in pr.labels for w in wanted))
        elif a.kind == ActionKind.PR_MERGE:
            row["total"] += 1
            row["matched"] += int(pr.state.value == "MERGED")
        else:
            row["unknown"] += 1
    return {
        "shadowed": len(shadow),
        "kinds": {
            kind: {
                **row,
                "agreement": round(row["matched"] / row["total"], 2)
                if row["total"]
                else None,
            }
            for kind, row in scores.items()
        },
    }


REVIEWED_STATES = ("UP_TO_DATE", "FOLLOWUP_REVIEW", "APPROVED_NEW_COMMITS")
"""Review states in which the PR has a review already."""
LIVE_REVIEWS = (
    ActionStatus.PROPOSED,
    ActionStatus.QUEUED,
    ActionStatus.INTENT,
    ActionStatus.EXECUTED,
    ActionStatus.SHADOWED,
)
"""A review action that is, or may still become, a review on the PR."""


async def has_own_review(service: Service, repo: str, number: int, login: str) -> bool:
    """Whether ``login`` has a review of ``repo#number`` from the service: one they
    asked for (drafted for them) or posted as themselves, posted or still a draft."""
    me = login.lower()
    for record in await service.store.list_actions(
        repo=repo, number=number, kinds=[ActionKind.REVIEW_POST], limit=500
    ):
        if record.status not in LIVE_REVIEWS:
            continue
        mine = {
            record.post_as,
            record.action.draft_for,
            record.action.provenance.requested_by,
        }
        if me in {m.lower() for m in mine if m}:
            return True
    return False


async def may_review_own(
    service: Service, login: str, repo: str, number: int, state: str
) -> bool:
    """Whether ``login`` starts a review of their own of a PR that others' reviews
    cover (``state``): one of its owners or reviewers here, without a review of
    their own from the service. Their own review covers them as anyone's does."""
    if state not in REVIEWED_STATES:
        return False
    me = login.lower()
    if not any(
        a.login.lower() == me for a in await service.store.list_assignees(repo, number)
    ):
        return False
    return not await has_own_review(service, repo, number, login)


async def _request_review(
    service: Service,
    user: User,
    repo: str,
    number: int,
    agent: str | None = None,
    *,
    full: bool = False,
    reproduce: bool = False,
    fresh: bool = False,
) -> dict[str, Any]:
    """Publish a review request for one PR and say what it will run.

    One review per PR, head commit, and agent by default: when the same agent is
    already reviewing this commit, or left a draft for it, the request joins that
    review instead of starting another, whoever asked first. A different agent may
    review the same commit. A PR's owner or reviewer whose own review it lacks gets
    one of their own, whatever others' reviews cover (``may_review_own``); it joins
    only their own review in progress. With ``fresh``, the requester starts a new
    review of their own even while someone else is running or already drafted the
    same agent (still joining their own running job on that same agent to avoid
    double-clicks). With ``full``, a PR reviewed before is reviewed whole again
    instead of followed up; it joins only a full review asked for, and a full
    review's draft.
    """
    out: dict[str, Any] = {"repo": repo, "number": number}
    refused = await review_refusal(service, user, repo, number)
    if refused:
        return {**out, "run": "skip", "reason": refused}
    pr = await service.store.get_snapshot(repo, number)
    profile = await service.profiles.active(repo)
    if pr is None or profile is None:
        return {
            **out,
            "run": "skip",
            "reason": "unknown PR or repository without a profile",
        }
    ids = service.info.identities | set(profile.people.review_identities)
    state = classify_review_state(
        pr,
        ids,
        profile.comments.legacy_markers,
        include_drafts=True,
        own_actions=await service.posted_as_people(repo),
    ).state
    own = await may_review_own(service, user.login, repo, number, state)
    if state == "UP_TO_DATE" and not own and not full and not fresh:
        return {**out, "run": "skip", "reason": "already reviewed at the current head"}
    effective_full = full or (fresh and state == "UP_TO_DATE" and not own)
    run = (
        "followup"
        if state in ("FOLLOWUP_REVIEW", "APPROVED_NEW_COMMITS")
        and not own
        and not effective_full
        else "review"
    )
    route = profile.route(run, service.settings.routing)
    default_agent = await service.runs_on_for(route, user.login, run)
    chosen = agent or default_agent
    known = getattr(service.a.agents, "runtimes", None)
    if agent and known is not None and agent not in known:
        return {**out, "run": "skip", "reason": f"no enabled agent named {agent!r}"}
    if agent and not service.agent_ready(agent):
        return {
            **out,
            "run": "skip",
            "reason": f"{agent} is not installed on this host",
        }
    head = pr.head_sha[:12]
    active = [JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING]
    for job in await service.store.list_jobs(active, repo=repo):
        if job.playbook not in ("review", "followup") or job.number != number:
            continue
        first = job.events[0] if job.events else {}
        payload = first.get("payload") or {}
        if (own or fresh) and str(
            payload.get("by") or ""
        ).lower() != user.login.lower():
            continue
        if effective_full and not payload.get("full"):
            continue
        job_route = profile.route(job.playbook, service.settings.routing)
        existing_agent = payload.get("agent") or await service.runs_on_for(
            job_route, payload.get("by"), job.playbook
        )
        if (first.get("sha") or "")[:12] == head and existing_agent == chosen:
            return {
                **out,
                "run": "joined",
                "by": payload.get("by"),
                "agent": chosen,
                "state": state,
                "event": first.get("id") or job.id,
            }
    pending_reviews = {
        r.action.id: r
        for r in await service.store.list_actions(
            repo=repo,
            number=number,
            kinds=[ActionKind.REVIEW_POST],
            statuses=[ActionStatus.PROPOSED],
            limit=100,
            payload=["runtime", "kind"],
        )
    }
    for proposal in await service.store.list_proposals(ProposalState.PENDING, repo):
        record = pending_reviews.get(proposal.action_id)
        if (
            record is not None
            and record.action.kind == ActionKind.REVIEW_POST
            and record.action.number == number
            and (record.action.head_sha or "")[:12] == head
            and record.action.payload.get("runtime") == chosen
            and not own
            and not fresh
            and not (effective_full and record.action.payload.get("kind") == "followup")
        ):
            return {
                **out,
                "run": "drafted",
                "by": proposal.requested_by,
                "agent": chosen,
                "proposal": proposal.id,
                "state": state,
            }
    event = Event(
        kind=EventKind.DASHBOARD_COMMAND,
        repo=repo,
        number=number,
        sha=pr.head_sha,
        payload={
            "command": "review",
            "by": user.login,
            "source": "dashboard",
            **({"agent": agent} if agent else {}),
            **({"own": True} if own else {}),
            **({"full": True} if effective_full else {}),
            **({"reproduce": True} if reproduce else {}),
            **({"fresh": True} if fresh else {}),
        },
        source="dashboard",
    )
    await service.bus.publish(event)
    if pr.state == PrState.OPEN and pr.head_sha:
        await service.pipeline.supersede_review_drafts(repo, number, pr.head_sha)
    return {
        **out,
        "run": run,
        "event": event.id,
        "state": state,
        "agent": chosen,
        **({"own": True} if own else {}),
        **({"full": True} if effective_full else {}),
        **({"reproduce": True} if reproduce else {}),
        **({"fresh": True} if fresh else {}),
    }


async def review_qualities(service: Service, repo: str) -> dict[int, ReviewQuality]:
    """Per reviewed PR of ``repo``: its quality as its latest review found it."""
    by_pr: dict[int, list[ActionRecord]] = {}
    for record in await service.store.list_actions(
        repo=repo, kinds=[ActionKind.REVIEW_POST], limit=5000, payload=QUALITY_PAYLOAD
    ):
        if record.action.number is not None:
            by_pr.setdefault(record.action.number, []).append(record)
    assessed = await assessed_qualities(service.store, repo, list(by_pr.keys()))
    out = {}
    for number, records in by_pr.items():
        quality = review_quality(records, assessed.get(number))
        if quality is not None:
            out[number] = quality
    return out


async def review_activity(service: Service, repo: str) -> dict[int, dict[str, Any]]:
    """Per PR: the latest review or follow-up job, a pending draft, and the last posted review."""
    out: dict[int, dict[str, Any]] = {}
    for job in await service.store.list_jobs(
        repo=repo, limit=500, playbooks=["review", "followup"]
    ):
        if job.number is None or job.forked_from:
            # A person's copy of a review's conversation reviews nothing itself.
            continue
        row = out.setdefault(job.number, {})
        if "job" not in row:
            payload = (job.events[0].get("payload") if job.events else None) or {}
            row["job"] = {
                "id": job.id,
                "playbook": job.playbook,
                "status": job.status,
                "updated_at": job.updated_at.isoformat(),
                "result": job.result,
                "error": job.error,
                "by": payload.get("by"),
                "agent": payload.get("agent"),
            }
    pending_proposals, pending_review_actions, executed_reviews = await asyncio.gather(
        service.store.list_proposals(ProposalState.PENDING, repo),
        service.store.list_actions(
            repo=repo,
            kinds=[ActionKind.REVIEW_POST],
            statuses=[ActionStatus.PROPOSED],
            limit=500,
            payload=[],
        ),
        service.store.list_actions(
            repo=repo,
            kinds=[ActionKind.REVIEW_POST],
            statuses=[ActionStatus.EXECUTED],
            limit=500,
            payload=[],
        ),
    )
    pending_by_id = {r.action.id: r for r in pending_review_actions}
    for proposal in pending_proposals:
        record = pending_by_id.get(proposal.action_id)
        if record is None or record.action.number is None:
            continue
        out.setdefault(record.action.number, {}).setdefault(
            "draft",
            {
                "proposal": proposal.id,
                "for": proposal.requested_by,
                "sha": (record.action.head_sha or "")[:7],
            },
        )
    for record in executed_reviews:
        if record.action.number is not None:
            out.setdefault(record.action.number, {}).setdefault(
                "posted",
                {"sha": (record.action.head_sha or "")[:7], "by": record.approver},
            )
    return out
