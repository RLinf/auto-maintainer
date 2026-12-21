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

"""Agents' work as people follow it: each job that runs an agent, live (design 5.13).

A job's view has who asked for it, which agent runs it, the agent's steps so far, what
the agent said when it finished, the questions it waits on, and what it produced
(proposals and actions). Viewing needs write access to the job's repository, like every
other page; stopping a job needs to be the person who asked for it or a maintainer of
the repository, checked live.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..domain.access import Grant
from ..domain.actions import ActionKind, Proposal, ProposalState
from ..domain.agents import AgentQuestion, QuestionState, TaskKind
from ..domain.events import Event, EventKind
from ..domain.labs import offered, owns, unusable
from ..domain.memory import profile_path
from ..domain.permissions import Permission
from ..domain.profile import LabBinding
from ..domain.progress import RESUMABLE_PLAYBOOKS, JobStep
from ..domain.records import ActionRecord, Job, JobStatus
from ..domain.snapshot import PrSnapshot
from ..profiles.layers import ProfileError, parse_yaml
from ..service import Service
from .api import (
    access_of,
    machine_refusal,
    may_view,
    repo_param,
    require_grant,
    require_propose,
    require_view,
    sees_internals,
    service_of,
    shows_gate,
    shows_owner,
    visible_repos,
)
from .auth import User, current_user
from .chat import check_agent

AGENT_PLAYBOOKS = {
    "review": "review",
    "followup": "followup",
    "fix": "fix",
    "reproduce": "reproduce",
    "onboard": "onboard",
    "self_improve": "self_improve",
    "evaluate": "evaluate",
    "quality": "review",
    "quick_quality": "evaluate",
    "merge_base": "fix",
    "fix_ci": "fix",
    "ci_doctor": "ci_diagnose",
    "ci_rules": "onboard",
    "issue_evaluate": "issue_evaluate",
    "issue_diagnose": "issue_diagnose",
    "issue_comment_triage": "issue_comment_triage",
    "classify": "classify",
    "mainline_sync": "mainline_plan",
    "dispatch_plan": "mainline_plan",
}
"""Playbooks whose work is an agent's, and the task kind of their main agent run:
the Agents' work list shows their jobs, and a live view opened by the request that
started one finds it here first (``_job``)."""

ASKED_FOR = {EventKind.DASHBOARD_COMMAND.value, EventKind.PRIORITY_RESCORE.value}
"""Kinds of the events that start scoring someone waits for: a maintainer's request,
or a rubric change that needs every dimension scored again."""

ACTIVE = (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING, JobStatus.PAUSED)


def _is_resumable(job: Job) -> bool:
    """Whether ``job`` can be resumed via ``POST /api/jobs/{job_id}/resume``."""
    return job.status == JobStatus.PAUSED or (
        job.status == JobStatus.FAILED and job.playbook in RESUMABLE_PLAYBOOKS
    )


def _first_kind(job: Job) -> str | None:
    first = job.events[0] if job.events else {}
    return first.get("kind") if isinstance(first, dict) else None


def _payload(job: Job) -> dict[str, Any]:
    first = job.events[0] if job.events else {}
    return (first.get("payload") if isinstance(first, dict) else None) or {}


async def _default_agent(service: Service, job: Job, by: str | None) -> str | None:
    """The agent ``job`` runs on before it says: its requester's own, else its
    route's."""
    kind = (
        "self_improve"
        if job.playbook == "fix_ci" and _payload(job).get("service_pr")
        else AGENT_PLAYBOOKS.get(job.playbook)
    )
    if kind is None:
        return None
    profile = await service.profiles.active(job.repo) if job.repo else None
    route = (
        profile.route(kind, service.info.routing)
        if profile
        else service.info.routing.get(kind)
    )
    return await service.runs_on_for(route, by, kind)


async def slot_view(
    service: Service, job: Job, queued: list[Job] | None = None
) -> dict[str, Any] | None:
    """For a job queued to start now, the slots of its pool: how many run at once
    (``size``), how many run now for people (``people``) and for the service itself
    (``service``), how many are ``free`` for it, and how many queued jobs go first
    (``ahead``). ``None`` for a job that is not waiting for a slot. ``queued`` is the
    queue when the caller already read it."""
    now = service.clock.now()
    if job.status != JobStatus.QUEUED or (job.not_before and job.not_before > now):
        return None
    slots = service.engine.slots(job.pool)
    if queued is None:
        queued = await service.store.list_jobs([JobStatus.QUEUED], limit=1000)
    mine = job.asked_by is not None
    ahead = sum(
        1
        for other in queued
        if other.pool == job.pool
        and other.id != job.id
        and not (other.not_before and other.not_before > now)
        and (
            (other.asked_by is not None, -other.created_at.timestamp())
            > (mine, -job.created_at.timestamp())
        )
    )
    free = slots["free"] if mine else max(0, slots["free"] - slots["service"])
    return {**slots, "free": free, "ahead": ahead}


class _WorkBatch:
    """Shared reads across the jobs of one ``/work`` listing, so a page of jobs does
    not query questions, proposals, actions, snapshots, or steps per job."""

    def __init__(
        self,
        steps_by_job: dict[str, list[JobStep]],
        questions_by_job: dict[str, list[AgentQuestion]],
        proposals_by_action: dict[str, Proposal],
        actions_by_job: dict[str, list[ActionRecord]],
        snapshots: dict[tuple[str, int], PrSnapshot | None],
    ) -> None:
        self.steps_by_job = steps_by_job
        self.questions_by_job = questions_by_job
        self.proposals_by_action = proposals_by_action
        self.actions_by_job = actions_by_job
        self.snapshots = snapshots
        self.default_agents: dict[tuple[str | None, str, str | None], str | None] = {}


async def _work_batch(service: Service, jobs: list[Job]) -> _WorkBatch:
    if not jobs:
        return _WorkBatch({}, {}, {}, {}, {})
    steps_by_job = await service.progress.steps_many([j.id for j in jobs])
    questions_by_job: dict[str, list[AgentQuestion]] = {}
    for q in await service.store.list_questions(QuestionState.PENDING):
        if q.job_id:
            questions_by_job.setdefault(q.job_id, []).append(q)
    proposals_by_action = {
        p.action_id: p
        for p in await service.store.list_proposals(ProposalState.PENDING)
    }
    repos = sorted({j.repo for j in jobs if j.repo})
    actions_by_job: dict[str, list[ActionRecord]] = {}
    snapshots: dict[tuple[str, int], PrSnapshot | None] = {}
    for record in await service.store.list_actions(
        job_ids=[j.id for j in jobs], limit=10_000, payload=[]
    ):
        jid = record.action.provenance.job_id
        if jid:
            actions_by_job.setdefault(jid, []).append(record)
    for repo_name in repos:
        for snap in await service.store.list_snapshots(repo_name, open_only=True):
            snapshots[(repo_name, snap.number)] = snap
    return _WorkBatch(
        steps_by_job,
        questions_by_job,
        proposals_by_action,
        actions_by_job,
        snapshots,
    )


async def job_view(
    service: Service,
    job: Job,
    *,
    steps: bool = False,
    me: str | None = None,
    queued: list[Job] | None = None,
    batch: _WorkBatch | None = None,
    asked: bool = False,
) -> dict[str, Any]:
    """What the dashboard shows about ``job``; with ``asked``, also whom each of its
    questions is for (``_asked``), for ``personal`` to fill in a viewer's fields."""
    payload = _payload(job)
    by = payload.get("by")
    found = (
        batch.steps_by_job.get(job.id, [])
        if batch is not None
        else await service.progress.steps(job.id)
    )
    ran = next((s.runtime for s in found if s.kind == "start"), None)
    final = final_output(found, job.playbook) if steps else None
    questions = (
        batch.questions_by_job.get(job.id, [])
        if batch is not None
        else [
            q
            for q in await service.store.list_questions(QuestionState.PENDING, job.repo)
            if q.job_id == job.id
        ]
    )
    produced = []
    if job.repo:
        if batch is not None:
            pending = batch.proposals_by_action
            records = batch.actions_by_job.get(job.id, [])
        else:
            pending = {
                p.action_id: p
                for p in await service.store.list_proposals(
                    ProposalState.PENDING, job.repo
                )
            }
            records = [
                r
                for r in await service.store.list_actions(
                    repo=job.repo, number=job.number, limit=200, payload=[]
                )
                if r.action.provenance.job_id == job.id
            ]
        for record in records:
            proposal = pending.get(record.action.id)
            produced.append(
                {
                    "id": record.action.id,
                    "kind": record.action.kind,
                    "status": record.status,
                    "proposal": proposal.id if proposal else None,
                    "for": record.action.draft_for,
                }
            )
    pr: PrSnapshot | None = None
    issue_title: str | None = None
    if job.repo and job.number:
        key = (job.repo, job.number)
        if batch is not None and key in batch.snapshots:
            pr = batch.snapshots[key]
        else:
            pr = await service.store.get_snapshot(job.repo, job.number)
            if batch is not None:
                batch.snapshots[key] = pr
        if pr is None and job.playbook in (
            "issue_evaluate",
            "issue_diagnose",
            "issue_comment_triage",
        ):
            iss = await service.store.get_issue_snapshot(job.repo, job.number)
            issue_title = iss.title if iss else None
    agent = payload.get("agent") or ran
    if not agent:
        agent_key = (job.repo, job.playbook, (by or "").lower() or None)
        if batch is not None and agent_key in batch.default_agents:
            agent = batch.default_agents[agent_key]
        else:
            agent = await _default_agent(service, job, by)
            if batch is not None:
                batch.default_agents[agent_key] = agent
    out: dict[str, Any] = {
        "id": job.id,
        "playbook": job.playbook,
        "status": job.status,
        "repo": job.repo,
        "number": job.number,
        "title": pr.title if pr else issue_title,
        "by": by,
        "mine": bool(me and by and by.lower() == me.lower()),
        "agent": agent,
        "account": payload.get("resume_account") or None,
        "resumable": _is_resumable(job),
        "note": payload.get("note") or None,
        "batch": payload.get("batch"),
        "forked_from": {"job": job.forked_from, "by": payload.get("forked_from_by")}
        if job.forked_from
        else None,
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
        "error": job.error,
        "result": job.result,
        "wait": job.wait.reason if job.wait else None,
        "slot": await slot_view(service, job, queued),
        "questions": [q.id for q in questions],
        "questions_for_me": sum(
            1
            for q in questions
            if me and (q.asked_for or "").lower() in ("", me.lower())
        ),
        "produced": produced,
        "last_step": found[-1].model_dump(mode="json") if found else None,
        "final": final,
    }
    if steps:
        out["steps"] = [s.model_dump(mode="json") for s in found]
        out["listening"] = service.a.agents.listening(job.id)
        out["instructions"] = [
            i.model_dump(mode="json") for i in await service.job_instructions(job.id)
        ]
    if asked:
        out["_asked"] = [(q.asked_for or "").lower() for q in questions]
    return out


def personal(shared: dict[str, Any], me: str) -> dict[str, Any]:
    """A view ``job_view`` built for everyone (``asked``), with ``me``'s own fields."""
    out = {k: v for k, v in shared.items() if k != "_asked"}
    me_ = me.lower()
    out["mine"] = bool(shared.get("by") and str(shared["by"]).lower() == me_)
    out["questions_for_me"] = sum(1 for a in shared.get("_asked", []) if a in ("", me_))
    return out


def final_output(steps: list[JobStep], playbook: str) -> str | None:
    """What the agent answered when it finished the job's own task: a review's whole
    answer, not its verifier's verdicts after it; a job run again shows its newest
    run's. Only a job's own view carries it: it runs to tens of thousands of
    characters, and lists never show it."""
    said = [s for s in steps if s.kind == "done" and s.output]
    main = (
        [s for s in said if s.task_kind == playbook]
        or [s for s in said if s.task_kind != TaskKind.VERIFY]
        or said
    )
    return main[-1].output if main else None


JOB_VIEW_SECONDS = 1.0
"""How long one job's view is shared by everyone watching it at the same revision
(``JobProgress.revision``): a new step or status builds it anew, so this only joins
the tabs that reload on the same notice."""

_REQUESTS: OrderedDict[str, str] = OrderedDict()
"""The job each request event (``evt_...``) started, once found: a page that asked
for work polls by the request's id until it learns the job's."""
REQUESTS_KEPT = 4096


async def _sees_outside_repo(service: Service, user: User) -> bool:
    """Whether ``user`` sees jobs outside any repository (such as ``self_improve``):
    operators and the service's owner."""
    return (
        user.login in service.settings.operators
        or (await shows_owner(service, user.login)).allowed
    )


async def _job(service: Service, user: User, job_id: str) -> Job:
    """The job ``job_id`` names: a job id, or the id of the request event that
    started it (what the dashboard knows right after asking for the work)."""
    job = await service.store.get_job(_REQUESTS.get(job_id, job_id))
    if job is None and job_id.startswith("evt_"):
        # Agents' work first; then any playbook's recent jobs, so a request whose
        # playbook the list lacks still opens (it said "no such job yet" for a
        # lessons summary and a CI diagnosis).
        for playbooks in (list(AGENT_PLAYBOOKS), None):
            job = next(
                (
                    j
                    for j in await service.store.list_jobs(
                        limit=500, playbooks=playbooks
                    )
                    if j.events and j.events[0].get("id") == job_id
                ),
                None,
            )
            if job is not None:
                break
        if job is not None:
            _REQUESTS[job_id] = job.id
            while len(_REQUESTS) > REQUESTS_KEPT:
                _REQUESTS.popitem(last=False)
    if job is None:
        raise HTTPException(404, "no such job yet")
    if job.repo:
        await require_view(service, user, job.repo)
    elif (_payload(job).get("by") or "").lower() != user.login.lower() and not (
        await _sees_outside_repo(service, user)
    ):
        raise HTTPException(
            403,
            "only operators, the service's owner, and whoever asked see jobs outside "
            "repositories",
        )
    return job


class MachineUseBody(BaseModel):
    """How a repository uses a test machine (its profile's ``labs.<name>``)."""

    use: bool = True
    setup: str = Field(default="", max_length=2000)
    timeout_seconds: int | None = Field(default=None, ge=60, le=6 * 3600)
    forbid: list[str] = Field(default_factory=list)
    protected_paths: list[str] = Field(default_factory=list)


class ReproduceBody(BaseModel):
    lab: str
    note: str = Field(default="", max_length=2000)
    """What to check, when the PR does not make it obvious."""
    agent: str | None = None


class ResumeJobBody(BaseModel):
    instruction: str = Field(
        default="",
        max_length=20_000,
        description="Optional steering instruction to apply when the job resumes.",
    )
    agent: str | None = Field(
        default=None,
        description=(
            "Optional agent runtime to switch to before resuming (e.g. 'codex', "
            "'claude-code', 'antigravity', 'gemini'); pass empty string to reset "
            "to default routing; omit to keep the current agent."
        ),
    )
    account: Literal["service", "own", "default"] | None = Field(
        default=None,
        description=(
            "Optional account to run the resumed job on: 'service' for the "
            "service's shared account, 'own' for your personal account under "
            "My agents, or 'default' to follow normal account selection."
        ),
    )


class SteerJobBody(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)
    """Steering instruction delivered live or queued for the job's next step."""


async def _require_job_control(
    service: Service, user: User, job: Job, verb: str
) -> None:
    """403 unless ``user`` asked for ``job``, maintains its repository, or operates
    the service for outside-repository jobs."""
    by = (_payload(job).get("by") or "").lower()
    if by == user.login.lower():
        return
    allowed = (
        (await service.a.forge.get_permission(job.repo, user.login)).at_least(
            Permission.MAINTAIN
        )
        if job.repo
        else (
            user.login in service.settings.operators
            or (await service.service_gate(user.login)).allowed
        )
    )
    if not allowed:
        raise HTTPException(
            403,
            f"only the person who asked for this job or a maintainer of the "
            f"repository can {verb} it",
        )


def _machine_entry(entry: dict[str, Any], body: MachineUseBody) -> dict[str, Any]:
    """``labs.<machine>`` of a settings layer with ``body`` applied; keys the body
    leaves empty are removed, and keys it does not cover (template paths) are kept."""
    entry["use"] = body.use
    setup = body.setup.strip()
    if setup:
        entry["setup"] = setup
    else:
        entry.pop("setup", None)
    if body.timeout_seconds:
        entry["timeout_seconds"] = body.timeout_seconds
    else:
        entry.pop("timeout_seconds", None)
    guard = dict(entry.get("guard") or {})
    forbid = [f.strip() for f in body.forbid if f.strip()]
    if forbid:
        guard["forbid"] = forbid
    else:
        guard.pop("forbid", None)
    if guard:
        entry["guard"] = guard
    else:
        entry.pop("guard", None)
    paths = [x.strip() for x in body.protected_paths if x.strip()]
    if paths:
        entry["protected_paths"] = paths
    else:
        entry.pop("protected_paths", None)
    return entry


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.get("/labs")
    async def labs(
        request: Request, repo: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """The test machines offered to ``repo``, each with whether the repository
        uses it and how; and whether the user may change that."""
        service = service_of(request)
        await require_view(service, user, repo_param(repo))
        profile = await service.profiles.active(repo)
        gate = await shows_gate(service, user, repo, profile) if profile else None
        internals = await sees_internals(service, user)
        effective = await access_of(service, user, repo)
        out = []
        for name in offered(service.machines, repo, user.login):
            machine = service.machines[name]
            if not owns(machine, user.login) and (
                not effective.can(Grant.USE_MACHINES)
                or (
                    effective.limits.machines is not None
                    and name not in effective.limits.machines
                )
            ):
                # The service's machines are offered only to who may use them.
                continue
            binding = profile.labs.get(name) if profile else None
            out.append(
                {
                    "name": name,
                    "mine": bool(machine.owner),
                    "description": machine.description,
                    "suited_for": machine.suited_for,
                    "transport": machine.transport,
                    # How it is reached: a person's own machine, or for those
                    # who run the service (``sees_internals``).
                    "host": machine.host if internals or machine.owner else None,
                    "workdir": machine.workdir,
                    "machine_setup": machine.setup,
                    "machine_timeout_seconds": machine.timeout_seconds,
                    "machine_forbid": machine.forbid,
                    "used": bool(machine.owner)
                    or (binding is not None and binding.use),
                    "setup": (binding.setup or "") if binding else "",
                    "timeout_seconds": binding.timeout_seconds if binding else None,
                    "forbid": binding.guard.forbid if binding else [],
                    "protected_paths": binding.protected_paths if binding else [],
                }
            )
        return {
            "repo": repo,
            "machines": out,
            "review_policy": (
                profile.rule(ActionKind.LAB_REVIEW).model_dump(mode="json")
                if profile
                else None
            ),
            "can_configure": bool(gate and gate.allowed),
            "reason": gate.reason if gate else f"{repo} has no approved profile yet",
        }

    @r.put("/repos/{repo:path}/labs/{lab}")
    async def use_machine(
        request: Request,
        repo: str,
        lab: str,
        body: MachineUseBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Change how the repository uses a test machine, in its settings layer: a
        maintainer of the repository applies it by making it, anyone else proposes
        it."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_view(service, user, repo)
        machine = service.machines.get(lab)
        if machine is None or machine.owner or not machine.serves(repo):
            # A person's own machine is theirs to set up, not a repository's.
            raise HTTPException(404, f"there is no test machine {lab!r} for {repo}")
        current = await service.profiles.active(repo)
        if current is None:
            raise HTTPException(409, f"{repo} has no approved profile yet")
        layer = parse_yaml(
            await service.a.memory.read_text(profile_path(repo)) or "", "settings"
        )
        labs = dict(layer.get("labs") or {})
        for pattern in body.forbid:
            try:
                re.compile(pattern)
            except re.error as e:
                raise HTTPException(
                    422, f"{pattern!r} is not a regular expression ({e})"
                ) from e
        entry = _machine_entry(dict(labs.get(lab) or {}), body)
        try:
            LabBinding.model_validate(entry)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        labs[lab] = entry
        layer["labs"] = labs
        what = f"labs: {'use' if body.use else 'stop using'} {lab}"
        await require_propose(service, user, repo)
        try:
            merged, change = await service.profiles.propose_memory_layer(
                repo, layer, user.login, what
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

    @r.post("/prs/{repo:path}/{number:int}/reproduce")
    async def reproduce(
        request: Request,
        repo: str,
        number: int,
        body: ReproduceBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Have the review skill's reproduction agent reproduce the PR on the machine,
        at once: the request is its approval (``pipeline.RUN_ON_REQUEST``)."""
        service = service_of(request)
        repo = repo_param(repo)
        await require_view(service, user, repo)
        profile = await service.profiles.active(repo)
        why = unusable(
            repo,
            body.lab,
            service.machines.get(body.lab),
            profile.labs.get(body.lab) if profile else None,
            user.login,
        )
        if why:
            raise HTTPException(409, why)
        pr = await service.store.get_snapshot(repo, number)
        if pr is None:
            raise HTTPException(404, f"{repo}#{number} is not known yet")
        await require_grant(service, user, repo, Grant.FIX, "have PRs reproduced")
        refused = await machine_refusal(service, user, repo, body.lab, pr)
        if refused:
            raise HTTPException(403, refused)
        event = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=repo,
            number=number,
            sha=pr.head_sha,
            payload={
                "command": "reproduce",
                "by": user.login,
                "lab": body.lab,
                **({"agent": body.agent} if body.agent else {}),
                **({"note": body.note} if body.note else {}),
            },
            source="dashboard",
        )
        await service.bus.publish(event)
        return {"repo": repo, "number": number, "event": event.id, "lab": body.lab}

    @r.get("/work")
    async def work(
        request: Request,
        everyone: bool = False,
        days: int = 7,
        repo: str | None = None,
        number: int | None = None,
        playbook: str | None = None,
        user: User = Depends(current_user),
    ) -> Response:
        """Agent jobs in the user's repositories (or in ``repo``, on PR ``number``, of
        ``playbook``): running ones, then those that ended in the last ``days``, newest
        first; only the user's own unless ``everyone``."""
        service = service_of(request)
        if repo is not None:
            await require_view(service, user, repo_param(repo))
            visible = {repo}
        else:
            visible = set(await visible_repos(service, user))
        key = (
            "work",
            user.login.lower(),
            everyone,
            days,
            repo,
            number,
            playbook,
            tuple(sorted(visible)),
        )

        # Others' work shows only where the user's role lets them see it.
        others = {
            r: (await access_of(service, user, r)).can(Grant.SEE_OTHERS_WORK)
            for r in visible
        }

        async def compute() -> list[dict[str, Any]]:
            code_repo = service.settings.code_repo if repo is None else None
            code_visible: bool | None = None
            outside_visible: bool | None = None
            since = service.clock.now() - timedelta(days=max(1, min(days, 90)))
            if playbook is not None and playbook not in AGENT_PLAYBOOKS:
                return []
            playbooks = [playbook] if playbook is not None else list(AGENT_PLAYBOOKS)
            seen: dict[str, Job] = {}
            for job in await service.store.list_jobs(
                list(ACTIVE),
                repo=repo,
                limit=500,
                playbooks=playbooks,
                number=number,
            ):
                seen[job.id] = job
            for job in await service.store.list_jobs(
                repo=repo,
                limit=500,
                playbooks=playbooks,
                number=number,
                updated_since=since,
            ):
                seen.setdefault(job.id, job)
            candidates: list[Job] = []
            me_lower = user.login.lower()
            for job in seen.values():
                by = (_payload(job).get("by") or "").lower()
                if job.repo is None:
                    if repo is not None:
                        continue
                    if by != me_lower:
                        if outside_visible is None:
                            outside_visible = await _sees_outside_repo(service, user)
                        if not outside_visible:
                            continue
                elif job.repo not in visible:
                    if not code_repo or job.repo != code_repo:
                        continue
                    if code_visible is None:
                        code_visible = await may_view(service, user, code_repo)
                    if not code_visible:
                        continue
                if job.status not in ACTIVE and job.updated_at < since:
                    continue
                if not everyone and by != me_lower:
                    continue
                if by != me_lower and job.repo in others and not others[job.repo]:
                    continue
                if (
                    job.playbook == "quick_quality"
                    and number is None
                    and job.status not in ACTIVE
                ):
                    # Quick scores run for every open PR in the background: a finished
                    # one shows on its PR, not in lists across PRs.
                    continue
                candidates.append(job)
            batch = await _work_batch(service, candidates)
            queued = (
                await service.store.list_jobs([JobStatus.QUEUED], limit=1000)
                if any(j.status == JobStatus.QUEUED for j in candidates)
                else []
            )
            out = []
            for job in candidates:
                if (
                    job.playbook in ("evaluate", "classify", "mainline_sync")
                    and _first_kind(job) not in ASKED_FOR
                    and not batch.steps_by_job.get(job.id)
                ):
                    # Scoring or classification nobody asked for mostly runs no agent
                    # (a PR changed a little, or skipped): it shows once an agent
                    # works on it.
                    continue
                view = await job_view(
                    service, job, me=user.login, queued=queued, batch=batch
                )
                if (
                    job.status not in ACTIVE
                    and (job.result or {}).get("handed_to")
                    and view["last_step"] is None
                ):
                    # Another playbook took the same request (a follow-up for a PR that
                    # has no review yet): that one shows. Any other skip shows its
                    # reason, so a button pressed never seems to do nothing.
                    continue
                out.append(view)
            out.sort(
                key=lambda j: (j["status"] in ACTIVE, j["updated_at"]), reverse=True
            )
            return out[:100]

        return await request.app.state.recent.json(key, compute)

    @r.get("/jobs/{job_id}")
    async def get_job(
        request: Request, job_id: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        job = await _job(service, user, job_id)
        by = (_payload(job).get("by") or "").lower()
        if job.repo and by and by != user.login.lower() and service.serves(job.repo):
            await require_grant(
                service, user, job.repo, Grant.SEE_OTHERS_WORK, "see others' agent work"
            )
        # Everyone watching the job shares one view, built anew when the job or
        # its steps change.
        shared = await request.app.state.recent.shared(
            (
                "job-view",
                job.id,
                job.status,
                job.updated_at.isoformat(),
                service.progress.revision(job.id),
                service.a.agents.listening(job.id),
            ),
            lambda: job_view(service, job, steps=True, asked=True),
            seconds=JOB_VIEW_SECONDS,
        )
        return personal(shared, user.login)

    @r.post("/jobs/{job_id}/pause")
    async def pause_job(
        request: Request, job_id: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Pause an active job while keeping its worktree, agent session, lab session,
        and progress steps so it can be resumed later."""
        service = service_of(request)
        job = await _job(service, user, job_id)
        await _require_job_control(service, user, job, "pause")
        if job.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
            raise HTTPException(409, "this job has already finished")
        was_paused = job.status == JobStatus.PAUSED
        paused = await service.engine.pause_job(job.id, user.login)
        assert paused is not None
        if not was_paused and paused.status == JobStatus.PAUSED:
            await service.progress.note(
                paused.id, paused.repo, paused.number, f"Paused by {user.login}"
            )
        return await job_view(service, paused, steps=True, me=user.login)

    @r.post("/jobs/{job_id}/resume")
    async def resume_job(
        request: Request,
        job_id: str,
        body: ResumeJobBody | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Resume a paused job or a failed review/follow-up job from its kept
        session and worktree, optionally switching agent/account or appending a
        steering instruction before it runs."""
        service = service_of(request)
        job = await _job(service, user, job_id)
        await _require_job_control(service, user, job, "resume")
        if not _is_resumable(job):
            if job.status == JobStatus.FAILED:
                raise HTTPException(
                    409,
                    "only paused jobs and failed review or follow-up jobs can be resumed",
                )
            raise HTTPException(
                409, "only a paused or failed review/follow-up job can be resumed"
            )
        chosen_agent = (
            body.agent.strip() if body is not None and body.agent is not None else None
        )
        chosen_account = body.account if body is not None else None
        if chosen_agent:
            check_agent(service, chosen_agent)
        own_list: list[str] | None = None
        if chosen_account == "own":
            own_list = await service.own_agents(user.login)
            if chosen_agent:
                if chosen_agent not in own_list:
                    raise HTTPException(
                        409,
                        f"you do not have your own account enabled for {chosen_agent} "
                        "(enable it under Settings → Agents → My agents)",
                    )
            else:
                cur_agent = _payload(job).get("agent")
                if not cur_agent:
                    prev_steps = await service.progress.steps(job.id)
                    cur_agent = next(
                        (s.runtime for s in prev_steps if s.kind == "start"), None
                    )
                if cur_agent and str(cur_agent) in own_list:
                    chosen_agent = str(cur_agent)
                elif own_list:
                    chosen_agent = own_list[0]
                else:
                    raise HTTPException(
                        409,
                        "you have no personal agent account enabled "
                        "(enable one under Settings → Agents → My agents)",
                    )
        reset = getattr(service.a.agents, "reset_breakers", None)
        if callable(reset):
            target_agent = chosen_agent or _payload(job).get("agent")
            if not target_agent:
                prev_steps = await service.progress.steps(job.id)
                target_agent = next(
                    (s.runtime for s in prev_steps if s.kind == "start"), None
                )
            if target_agent:
                name = str(target_agent)
                if chosen_account == "own":
                    reset(name, account=user.login)
                elif chosen_account == "service":
                    reset(name, account=None)
                else:
                    reset(name, account=None)
                    if own_list is None:
                        own_list = await service.own_agents(user.login)
                    if name in own_list:
                        reset(name, account=user.login)
        if body is not None and body.instruction.strip():
            await service.steer_job(
                job, user.login, body.instruction, deliver_live=False
            )
        resumed = await service.engine.resume_job(
            job.id, user.login, agent=chosen_agent, account=chosen_account
        )
        assert resumed is not None
        details: list[str] = []
        if chosen_agent:
            details.append(f"agent={chosen_agent}")
        elif chosen_agent == "":
            details.append("agent=default")
        if chosen_account:
            details.append(f"account={chosen_account}")
        suffix = f" ({', '.join(details)})" if details else ""
        await service.progress.note(
            resumed.id,
            resumed.repo,
            resumed.number,
            f"Resumed by {user.login}{suffix}",
        )
        return await job_view(service, resumed, steps=True, me=user.login)

    @r.post("/jobs/{job_id}/steer")
    async def steer_job(
        request: Request,
        job_id: str,
        body: SteerJobBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """Send a steering instruction to a running job (delivered live when its
        agent listens) or queue it on a paused/queued/waiting job for when it runs
        or resumes."""
        service = service_of(request)
        job = await _job(service, user, job_id)
        await _require_job_control(service, user, job, "steer")
        if job.status not in ACTIVE:
            raise HTTPException(
                409, "only an active or paused job can receive steering instructions"
            )
        if not body.text.strip():
            raise HTTPException(422, "instruction cannot be empty")
        outcome = await service.steer_job(job, user.login, body.text)
        return {
            "job": await job_view(service, job, steps=True, me=user.login),
            "delivered": outcome["delivered"],
            "instruction": outcome["instruction"].model_dump(mode="json"),
            "removed_secrets": outcome["removed_secrets"],
        }

    @r.post("/jobs/{job_id}/stop")
    async def stop_job(
        request: Request, job_id: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        service = service_of(request)
        job = await _job(service, user, job_id)
        await _require_job_control(service, user, job, "stop")
        stopped = await service.engine.stop_job(job.id, user.login)
        assert stopped is not None
        return await job_view(service, stopped, steps=True, me=user.login)

    return r
