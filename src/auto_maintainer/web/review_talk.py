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

"""Reviewers talking with the agent about its review (design 5.13), and with the agent
that changed a PR about its change (``web/fix_talk.py``), on the same endpoints.

A review or follow-up job has one conversation, shared by everyone who may see its
repository and kept on the job's live view. While the agent writes the review, a
message goes to it at work (``AgentRunner.tell``), and the review it finishes answers
it. Once the review has a draft, reviewers ask why the agent found something, push
back, have it change the draft, or have it check more. Each such turn runs an agent in
a checkout of the reviewed commit, with the PR, the repository's review skill, the
review as it stands (reviewers' edits included), and the conversation so far, since
not every agent CLI can resume a session. A turn that changes the review returns it
whole: the service renders it as the playbook would. On a pending draft it is saved as
an edit by the reviewer who asked; on a review already posted it becomes a
``review.update`` draft that edits the posted text, as whoever posted it, once
approved. Nothing is posted without a decision. Questions the agent asks go to that
reviewer, on the same view.

The person who asked for the work, the PR's owners, and the repository's maintainers
talk in the conversation, and their turns change the work's draft (``talk_access``).
The PR's reviewers talk with the agent too, on a copy of their own (``fork_for``): a
job that runs nothing, with the conversation so far and a draft for them copied from
the work's (the review as it stands, posted or not; a change not yet pushed). Their
turns change only their copy, which they post or push as anyone does their own draft;
the original stays as it was. Their later messages in the original go to their copy.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..domain.access import Grant
from ..domain.actions import (
    ActionKind,
    ActionStatus,
    FixPrPayload,
    ProposalState,
    Provenance,
    ReviewPostPayload,
    ReviewUpdatePayload,
)
from ..domain.agents import AgentTask, TaskKind
from ..domain.diffs import commentable
from ..domain.events import Event, EventKind
from ..domain.ids import new_id, same_commit
from ..domain.labs import first_usable
from ..domain.memory import SignalKind
from ..domain.profile import RepoProfile, Route
from ..domain.progress import agent_session_key
from ..domain.records import ActionRecord, ChatMessage, ChatThread, Job, JobStatus
from ..domain.secrets import redact_secrets
from ..domain.snapshot import PrSnapshot
from ..playbooks.base import author_is_team
from ..playbooks.lessons import REVIEW_LESSONS_SCOPE
from ..playbooks.person_notes import load_notes, notes_block, remember_said
from ..playbooks.prompts import reproduction_block, schema_hint
from ..playbooks.review import reproduction_record
from ..playbooks.review_revise import (
    answer_model,
    apply_revision,
    names,
    owns_format,
    posted_update,
    posted_update_action,
    revision_blocks,
    task_kind_of,
)
from ..service import Service
from .api import (
    access_of,
    require_grant,
    service_of,
    takes_part,
)
from .auth import User, current_user
from .chat import (
    RESUMED_TURN,
    Resumed,
    apply_thread_agent,
    check_agent,
    keep_session,
    resumed_route,
    save_lessons,
    stopped_message,
    take_up_work,
    turn_route,
    work_session,
)
from .fix_talk import fix_draft, fix_turn, pending
from .jobs import ACTIVE, _job, _payload
from .live_turns import LiveTurns, Stopped
from .records import open_door, reading_line
from .translate import schedule_pretranslate_stored_action

log = logging.getLogger(__name__)

CHANGE_TALKS = {"fix", "fix_ci", "merge_base"}
"""Playbooks whose agent changes a PR (a ``pr.fix`` draft): their conversation is
about that change (``web/fix_talk.py``), whether or not the job drafted one."""

TALKS_ON = {"review", "followup", *CHANGE_TALKS}
"""Playbooks whose jobs have a conversation."""

_turns: dict[str, asyncio.Lock] = {}
"""One turn at a time per conversation, in this process."""


TALK = """You wrote the {what} of PR #{number} in {repo} given below, and {user}, a reviewer, is talking with you about it. They may ask why you found something, disagree with a finding, ask you to change the draft, or ask you to check more: other files, a test, the docs, a scenario.
- Answer in `reply`, plainly and briefly, in the language {user} writes in; point to code as `path:line`.
- Check before you answer: read the code in the working directory and its git history. Never post, push, or change the repository's files.
- Never run code on this machine: not the PR's code, its tests, builds, installs, or its workflow. A repository's code runs only on its test machines, through the service's reproduction. When {user} asks for a run, or agrees to one that would settle the question, put what it should check in `reproduce`: the service starts the review skill's reproduction agent on the repository's test machine at once, and its record is added to the {what}. Say so in `reply`.
- When {user} asks for a change to the {what}, or what you check changes it, return the whole revised {what} in `{field}`: every finding, section, and line that should stay, word for word, including edits the reviewers made to the draft by hand. Leave `{field}` null when it stays as it is.
- When only {user} can settle something that would change your answer, ask them with your tool for asking the user.
- Leave `lessons` empty unless {user} explicitly asks to remember a repo-wide calibration rule for all future reviews of this repository (or clearly agrees to save one). Never extract single-module, subsystem, or file-specific architecture/design/implementation conventions into `lessons` — tell {user} in `reply` that those belong in the repository's own `AGENTS.md` or `.agents/skills/` instead. Never extract CLI/container/tool workarounds (`agent_lessons.md`) or rules already covered by the review skill or existing lessons.
{lessons_scope}
- The {what} is public, in {public_language}; scores, tiers, and other internal priorities never go in it."""


class TalkBody(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)
    agent: str | None = None


def thread_id_of(job: Job) -> str:
    return f"chat_{job.id}"


def _posted(record: ActionRecord) -> int | None:
    """The id of the review ``record`` posted on GitHub, if it was posted."""
    if record.status != ActionStatus.EXECUTED:
        return None
    review_id = record.external_ref.get("review_id")
    return int(review_id) if review_id else None


async def _revision(service: Service, record: ActionRecord) -> ActionRecord | None:
    """The pending ``review.update`` draft that edits the review ``record`` posted."""
    for other in await service.store.list_actions(
        repo=record.action.repo,
        number=record.action.number,
        kinds=[ActionKind.REVIEW_UPDATE],
        limit=200,
    ):
        if other.action.payload.get("revises") != record.action.id:
            continue
        proposal = await service.store.proposal_for_action(other.action.id)
        if proposal is not None and proposal.state == ProposalState.PENDING:
            return other
    return None


async def _draft(service: Service, job: Job) -> ActionRecord | None:
    """The review draft ``job`` produced, if it produced one."""
    for record in await service.store.list_actions(
        repo=job.repo, number=job.number, kinds=[ActionKind.REVIEW_POST], limit=200
    ):
        if record.action.provenance.job_id == job.id:
            return record
    return None


def _route(
    service: Service, profile: RepoProfile, kind: TaskKind, ran_on: str | None
) -> Route:
    """The review's route, on the agent that wrote the review while it is ready."""
    route = profile.route(str(kind), service.info.routing)
    if route is None:
        raise HTTPException(500, f"no agent route for {kind}")
    if ran_on and service.agent_ready(ran_on) and ran_on != route.primary:
        others = [a for a in [route.primary, *route.fallback] if a != ran_on]
        route = route.model_copy(update={"primary": ran_on, "fallback": others})
    return route


async def _checkout(
    service: Service,
    thread: ChatThread,
    record: ActionRecord,
    pr: PrSnapshot,
    head: str,
    *,
    resume_work: bool = True,
) -> tuple[Path, str]:
    """The conversation's checkout of ``head``, kept across turns while ``head``
    stays the same so a session can resume there, and the default branch."""
    info = await service.a.forge.get_repo(pr.repo)
    same_as_draft = same_commit(record.action.head_sha, head)
    if thread.workdir and Path(thread.workdir).is_dir():
        kept_sha = thread.workdir_sha or (
            record.action.head_sha if same_as_draft else None
        )
        if same_commit(kept_sha, head):
            if thread.workdir_sha != head:
                thread.workdir_sha = head
                await service.store.save_thread(thread)
            return Path(thread.workdir), info.default_branch
        await service.a.workspace.release(thread.workdir)
        thread.workdir = None
        thread.workdir_sha = None
        thread.session = None
    # The first checkout goes where the review's was, so its agent's session
    # resumes with everything it read, unless the PR has moved to a newer commit.
    can_resume = resume_work and same_as_draft
    kept = (
        await work_session(service, thread)
        if can_resume and not thread.workdir
        else None
    )
    path = await service.a.workspace.prepare(
        pr.repo,
        pr.number,
        head,
        info.default_branch,
        at=Path(kept["workdir"]) if kept else None,
    )
    thread.workdir = str(path)
    thread.workdir_sha = head
    if can_resume:
        take_up_work(service, thread, kept, path)
    else:
        thread.session = None
    await service.store.save_thread(thread)
    return path, info.default_branch


UNSHARED = {"by", "agent", "batch", "thread_id"}
"""What a copy does not take from the work's request: who asked, the agent they chose,
the batch it ran in, and the conversation to tell when it is done."""


def fork_key(job_id: str, login: str) -> str:
    return f"fork:{job_id}:{login.lower()}"


async def talk_access(
    service: Service, user: User, job: Job, *, live: bool = True
) -> str:
    """How ``user`` takes part in ``job``'s conversation: ``talk`` in it, changing
    the work's draft (who asked for the work, the PR's owners, who answer for it, and
    the repository's maintainers), ``fork`` (the PR's reviewers: their messages go to
    a copy of their own), or ``read``. A turn reads it ``live``; a view may show the
    maintainer check as kept for views."""
    assert job.repo
    asker = str(_payload(job).get("by") or "")
    effective = await access_of(service, user, job.repo)
    if not effective.can(Grant.DISCUSS):
        return "read"
    if asker and asker.lower() == user.login.lower():
        return "talk"
    me = user.login.lower()
    roles = (
        {
            a.role
            for a in await service.store.list_assignees(job.repo, job.number)
            if a.login.lower() == me
        }
        if job.number is not None
        else set()
    )
    if "owner" in roles:
        return "talk"
    if (await access_of(service, user, job.repo, recheck=live)).can(
        Grant.DECIDE_OTHERS
    ):
        return "talk"
    return "fork" if roles else "read"


async def require_seeing(service: Service, user: User, job: Job) -> None:
    """403 unless ``user`` may see ``job``'s conversation: theirs, a PR they review
    or own, or others' work their role lets them see (design 2.7)."""
    assert job.repo
    asker = str(_payload(job).get("by") or "").lower()
    me = user.login.lower()
    if not asker or asker == me:
        return
    if job.number is not None and await takes_part(
        service, user.login, job.repo, job.number
    ):
        return
    await require_grant(
        service, user, job.repo, Grant.SEE_OTHERS_WORK, "see others' agent work"
    )


async def fork_for(service: Service, user: User, job: Job) -> Job:
    """``user``'s copy of ``job``'s conversation: the one they have, else a new job
    holding the conversation so far and a draft for them copied from ``job``'s."""
    key = fork_key(job.id, user.login)
    found = await service.store.find_job(job.playbook, key)
    if found is not None:
        return found
    asked = {k: v for k, v in _payload(job).items() if k not in UNSHARED}
    now = service.clock.now()
    fork, new = await service.store.upsert_job(
        Job(
            playbook=job.playbook,
            key=key,
            repo=job.repo,
            number=job.number,
            pool=job.pool,
            status=JobStatus.DONE,
            events=[
                {
                    "id": new_id("evt"),
                    "kind": str(EventKind.DASHBOARD_COMMAND),
                    "repo": job.repo,
                    "number": job.number,
                    "payload": {
                        **asked,
                        "by": user.login,
                        "forked_from": job.id,
                        "forked_from_by": _payload(job).get("by"),
                    },
                }
            ],
            result={"forked_from": job.id},
            created_at=now,
            updated_at=now,
        )
    )
    if not new:
        return fork
    await _copy_draft(service, job, fork, user.login)
    original = await service.store.get_thread(thread_id_of(job))
    messages = await service.store.list_messages(original.id) if original else []
    thread = ChatThread(
        id=thread_id_of(fork),
        owner=user.login,
        title=f"{job.repo}#{job.number}",
        repo=job.repo,
        number=job.number,
        job_id=fork.id,
        agent=original.agent if original else None,
        forked_from=job.id,
        copied=len(messages),
    )
    await service.store.save_thread(thread)
    for m in messages:
        # What the original's answers drafted or started stays the original's.
        await service.store.add_message(
            m.model_copy(
                update={
                    "id": new_id("msg"),
                    "thread_id": thread.id,
                    "proposals": [],
                    "changes": [],
                    "jobs": [],
                    "requests": [],
                }
            )
        )
    return fork


async def _copy_draft(service: Service, job: Job, fork: Job, login: str) -> None:
    """A draft for ``login`` of what ``job`` drafted, as it stands, for ``fork``:
    a review (a posted one with its waiting edit) whatever became of it; a change
    unless it was pushed or is being pushed, since the PR has it then."""
    if job.playbook in CHANGE_TALKS:
        record = await fix_draft(service, job)
        if record is None or record.status in (
            ActionStatus.EXECUTED,
            ActionStatus.INTENT,
            ActionStatus.QUEUED,
        ):
            return
        payload = (
            FixPrPayload.model_validate(record.action.payload)
            .model_copy(update={"requested_by": login})
            .model_dump(mode="json")
        )
        what = "change"
    else:
        record = await _draft(service, job)
        if record is None:
            return
        payload = dict(record.action.payload)
        revision = await _revision(service, record) if _posted(record) else None
        if revision is not None:
            waiting = ReviewUpdatePayload.model_validate(revision.action.payload)
            payload["body"] = waiting.body
            payload["result"] = waiting.result or payload.get("result")
        what = "review"
    action = record.action.model_copy(
        update={
            "id": new_id("act"),
            "created_at": service.clock.now(),
            "payload": payload,
            "discriminator": f"fork:{fork.id}",
            "draft_for": login,
            "provenance": Provenance(
                job_id=fork.id, playbook=job.playbook, requested_by=login
            ),
            "rationale": f"{login}'s copy of the {what} of #{job.number}",
        }
    )
    await service.pipeline.submit(action, force_propose=True)


def build_router() -> APIRouter:
    r = APIRouter(prefix="/api/jobs")

    async def talk_job(service: Service, user: User, job_id: str) -> Job:
        job = await _job(service, user, job_id)
        if (
            job.playbook not in TALKS_ON
            or not job.repo
            or (job.number is None and job.playbook not in CHANGE_TALKS)
            # A merge into a self-improvement PR drafts a ``code.update`` for the
            # owner, on the service's own code: no repository's change to talk about.
            or _payload(job).get("service_pr")
        ):
            raise HTTPException(
                404,
                "only a review, a follow-up, or a change to a PR has a conversation",
            )
        return job

    @r.get("/{job_id}/talk")
    async def conversation(
        request: Request, job_id: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """The conversation about this review: its messages, the run answering now,
        and the draft it talks about (whether it can still change)."""
        service = service_of(request)
        job = await talk_job(service, user, job_id)
        await require_seeing(service, user, job)
        thread = await service.store.get_thread(thread_id_of(job))
        access = await talk_access(service, user, job, live=False)
        mine = (
            await service.store.find_job(job.playbook, fork_key(job.id, user.login))
            if access == "fork"
            else None
        )
        shared = {
            "access": access,
            "fork": mine.id if mine else None,
            "forked_from": {
                "job": job.forked_from,
                "by": _payload(job).get("forked_from_by"),
            }
            if job.forked_from
            else None,
            "copied": thread.copied if thread else 0,
        }
        if job.playbook in CHANGE_TALKS:
            record = await fix_draft(service, job)
            return {
                **shared,
                "subject": "fix",
                "thread": thread.id if thread else None,
                "agent": thread.agent if thread else None,
                "runtime": (
                    thread.runtime
                    if thread and thread.runtime
                    else (record.action.payload.get("runtime") if record else None)
                ),
                "live_run": thread.live_run if thread else None,
                "listening": service.a.agents.listening(job.id),
                "paused": job.status == JobStatus.PAUSED,
                "can_steer": job.status in ACTIVE,
                "posted": False,
                "revision": None,
                "messages": [
                    m.model_dump(mode="json")
                    for m in (
                        await service.store.list_messages(thread.id) if thread else []
                    )
                ],
                "draft": record.action.id if record else None,
                "draft_pending": await pending(service, record) is not None,
                "open": job.status not in ACTIVE,
            }
        record = await _draft(service, job)
        proposal = (
            await service.store.proposal_for_action(record.action.id)
            if record
            else None
        )
        revision = await _revision(service, record) if record else None
        return {
            **shared,
            "subject": "review",
            "thread": thread.id if thread else None,
            "agent": thread.agent if thread else None,
            "runtime": (
                thread.runtime
                if thread and thread.runtime
                else (record.action.payload.get("runtime") if record else None)
            ),
            "live_run": thread.live_run if thread else None,
            "listening": service.a.agents.listening(job.id),
            "paused": job.status == JobStatus.PAUSED,
            "can_steer": job.status in ACTIVE,
            "posted": bool(record and _posted(record)),
            "revision": revision.action.id if revision else None,
            "messages": [
                m.model_dump(mode="json")
                for m in (
                    await service.store.list_messages(thread.id) if thread else []
                )
            ],
            "draft": record.action.id if record else None,
            "draft_pending": bool(proposal and proposal.state == ProposalState.PENDING),
        }

    @r.get("/{job_id}/talk/steps")
    async def turn_steps(
        request: Request,
        job_id: str,
        run: str | None = None,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """What the agent did for one answer (``run``), or is doing now."""
        service = service_of(request)
        job = await talk_job(service, user, job_id)
        thread = await service.store.get_thread(thread_id_of(job))
        if thread is None:
            return {"run": None, "live": False, "steps": []}
        if run is None:
            run = thread.live_run
        elif run != thread.live_run and not any(
            m.run_id == run for m in await service.store.list_messages(thread.id)
        ):
            raise HTTPException(404, "no such run in this conversation")
        if run is None:
            return {"run": None, "live": False, "steps": []}
        return {
            "run": run,
            "live": run == thread.live_run,
            "steps": [
                s.model_dump(mode="json") for s in await service.progress.steps(run)
            ],
        }

    @r.post("/{job_id}/talk/stop")
    async def stop(
        request: Request, job_id: str, user: User = Depends(current_user)
    ) -> dict[str, Any]:
        """Stop the agent answering in a review's conversation: the review's asker
        or a maintainer, as for a turn. The review's own agent stops from its job."""
        service = service_of(request)
        job = await talk_job(service, user, job_id)
        assert job.repo
        asker = str(_payload(job).get("by") or "")
        if asker.lower() != user.login.lower() and not (
            await access_of(service, user, job.repo)
        ).can(Grant.DECIDE_OTHERS):
            raise HTTPException(
                403, "only the asker and people who may decide others' work stop it"
            )
        thread = await service.store.get_thread(thread_id_of(job))
        live = request.app.state.live_turns
        return {
            "stopped": await live.stop(thread.live_run if thread else None, user.login)
        }

    @r.post("/{job_id}/talk")
    async def say(
        request: Request,
        job_id: str,
        body: TalkBody,
        user: User = Depends(current_user),
    ) -> dict[str, Any]:
        """One turn: the reviewer's message and the agent's answer, which may revise
        the pending draft (saved as the reviewer's edit) or the posted review (a
        ``review.update`` draft) and save lessons. While the review is being written,
        the message goes to the agent at work instead."""
        service = service_of(request)
        job = await talk_job(service, user, job_id)
        assert job.repo
        asker = str(_payload(job).get("by") or "")
        what = "change" if job.playbook in CHANGE_TALKS else "review"
        await require_seeing(service, user, job)
        access = await talk_access(service, user, job)
        if access == "read" and not (await access_of(service, user, job.repo)).can(
            Grant.DISCUSS
        ):
            raise HTTPException(
                403,
                f"your role in {job.repo} does not let you talk with agents; the "
                "service's owner or a service admin can change that",
            )
        if access == "read":
            # A turn can revise the draft, so it is the asker's or a maintainer's;
            # the PR's owners and reviewers talk on a copy of their own.
            raise HTTPException(
                403,
                f"{asker or 'the service'} asked for this {what}; only they, the "
                f"PR's owners and reviewers, and the maintainers of {job.repo} talk "
                "to its agent",
            )
        if access == "fork":
            if job.status in ACTIVE:
                raise HTTPException(
                    409,
                    f"the agent is still at work on this {what}; once it is done, "
                    "your messages go to a copy of your own",
                )
            if job.playbook not in CHANGE_TALKS and await _draft(service, job) is None:
                raise HTTPException(409, f"this {what} has no draft to talk about")
            fork = await fork_for(service, user, job)
            return {**await _say(request, service, user, fork, body), "fork": fork.id}
        return await _say(request, service, user, job, body)

    async def _say(
        request: Request, service: Service, user: User, job: Job, body: TalkBody
    ) -> dict[str, Any]:
        """A turn in ``job``'s own conversation, for one who talks in it."""
        assert job.repo
        if body.agent:
            check_agent(service, body.agent)
        if service.a.agents.listening(job.id) or job.status in ACTIVE:
            return await _tell(service, user, job, body.text, body.agent)
        if job.playbook in CHANGE_TALKS:
            return await _fix_say(request, service, user, job, body)
        assert job.number is not None
        record = await _draft(service, job)
        if record is None:
            raise HTTPException(
                409,
                "the agent cannot take a message now: it is between steps, or its CLI "
                "cannot read one while it works. Send it once the review has a draft.",
            )
        profile = await service.profiles.active(job.repo)
        pr = await service.a.forge.get_pr(job.repo, job.number)
        if profile is None or pr is None:
            raise HTTPException(409, f"{job.repo}#{job.number} is not available now")
        lock = _turns.setdefault(thread_id_of(job), asyncio.Lock())
        if lock.locked():
            # A new message interrupts the turn still running.
            running = await service.store.get_thread(thread_id_of(job))
            if running is not None:
                await request.app.state.live_turns.stop(running.live_run, user.login)
        async with lock:
            return await _turn(
                service,
                user,
                job,
                record,
                profile,
                pr,
                body.text,
                getattr(request.app.state, "records", None),
                getattr(request.app.state, "live_turns", None),
                agent=body.agent,
            )

    async def _fix_say(
        request: Request, service: Service, user: User, job: Job, body: TalkBody
    ) -> dict[str, Any]:
        assert job.repo
        if job.status in ACTIVE:
            raise HTTPException(
                409,
                "the agent cannot take a message now: it is between steps, or its CLI "
                "cannot read one while it works. Send it once the change is drafted.",
            )
        profile = await service.profiles.active(job.repo)
        pr = (
            await service.a.forge.get_pr(job.repo, job.number)
            if job.number is not None
            else None
        )
        if profile is None or (job.number is not None and pr is None):
            target = f"{job.repo}#{job.number}" if job.number is not None else job.repo
            raise HTTPException(409, f"{target} is not available now")
        record = await fix_draft(service, job)
        lock = _turns.setdefault(thread_id_of(job), asyncio.Lock())
        if lock.locked():
            running = await service.store.get_thread(thread_id_of(job))
            if running is not None:
                await request.app.state.live_turns.stop(running.live_run, user.login)
        async with lock:
            thread = await service.store.get_thread(thread_id_of(job)) or ChatThread(
                id=thread_id_of(job),
                owner=user.login,
                title=f"{job.repo}#{job.number}"
                if job.number is not None
                else job.repo,
                repo=job.repo,
                number=job.number,
                job_id=job.id,
            )
            explicit_default = body.agent == ""
            ran_on = record.action.payload.get("runtime") if record else None
            sticky_runtime = None if explicit_default else (thread.runtime or ran_on)
            route = _route(service, profile, TaskKind.FIX, sticky_runtime)
            profile_route = profile.route(str(TaskKind.FIX), service.info.routing)
            default_agent = (
                await service.runs_on_for(profile_route, user.login, "fix")
                if explicit_default
                else (
                    sticky_runtime
                    if sticky_runtime and route.primary == sticky_runtime
                    else await service.runs_on_for(route, user.login, "fix")
                )
            )
            apply_thread_agent(service, thread, body.agent, default_agent=default_agent)
            await service.store.save_thread(thread)
            return await fix_turn(
                service,
                user,
                job,
                thread,
                record,
                profile,
                pr,
                body.text,
                route,
                getattr(request.app.state, "records", None),
                getattr(request.app.state, "live_turns", None),
                explicit_default=explicit_default,
                sticky_runtime=sticky_runtime,
            )

    return r


async def _tell(
    service: Service,
    user: User,
    job: Job,
    said: str,
    agent: str | None = None,
) -> dict[str, Any]:
    """Bring a reviewer's message to the agent writing the review (or queue it on
    an active/paused job for its next step or resume); the review it finishes
    answers it, and later turns read it in the conversation."""
    assert job.repo
    listening = service.a.agents.listening(job.id)
    outcome = await service.steer_job(
        job,
        user.login,
        said,
        deliver_live=listening,
        note=not listening,
    )
    if listening and not outcome["delivered"] and job.status not in ACTIVE:
        raise HTTPException(409, "the agent finished this step; send it again")
    text = outcome["instruction"].text
    removed = outcome["removed_secrets"]
    thread = await service.store.get_thread(thread_id_of(job)) or ChatThread(
        id=thread_id_of(job),
        owner=user.login,
        title=f"{job.repo}#{job.number}" if job.number is not None else job.repo,
        repo=job.repo,
        number=job.number,
        job_id=job.id,
    )
    apply_thread_agent(service, thread, agent)
    await service.store.save_thread(thread)
    message = ChatMessage(
        thread_id=thread.id,
        role="user",
        text=text,
        author=user.login,
        while_running=True,
    )
    await service.store.add_message(message)
    await remember_said(
        service.store,
        user.login,
        text,
        repo=job.repo,
        number=job.number,
        where="fix discussion" if job.playbook in CHANGE_TALKS else "review discussion",
        kind=SignalKind.REVIEW_DISCUSSION,
        message_id=message.id,
    )
    if removed:
        await service.store.add_message(
            ChatMessage(
                thread_id=thread.id,
                role="assistant",
                text="I removed what looked like a credential from your message "
                "before the agent read it.",
            )
        )
    return {**message.model_dump(mode="json"), "delivered": outcome["delivered"]}


async def _turn(
    service: Service,
    user: User,
    job: Job,
    record: ActionRecord,
    profile: RepoProfile,
    pr: PrSnapshot,
    said: str,
    door: Any = None,
    live: LiveTurns | None = None,
    *,
    agent: str | None = None,
    resumed: Resumed | None = None,
) -> dict[str, Any]:
    """One turn: ``said`` and the agent's answer; ``resumed``, the turn a restart cut
    off, whose message the conversation has already."""
    assert job.repo and job.number is not None
    thread = await service.store.get_thread(thread_id_of(job)) or ChatThread(
        id=thread_id_of(job),
        owner=user.login,
        title=f"{job.repo}#{job.number}",
        repo=job.repo,
        number=job.number,
        job_id=job.id,
    )
    payload = ReviewPostPayload.model_validate(record.action.payload)
    posted = _posted(record)
    pending_proposal = (
        await service.store.proposal_for_action(record.action.id)
        if posted is None
        else None
    )
    is_pending = (
        pending_proposal is not None and pending_proposal.state == ProposalState.PENDING
    )
    revision = await _revision(service, record) if posted else None
    if revision is not None:
        # The review as it stands is the revision waiting to be posted.
        pending = ReviewUpdatePayload.model_validate(revision.action.payload)
        payload = payload.model_copy(
            update={"body": pending.body, "result": pending.result or payload.result}
        )
    kind = task_kind_of(payload)
    explicit_default = agent == ""
    sticky_runtime = None if explicit_default else (thread.runtime or payload.runtime)
    base_route = _route(service, profile, kind, sticky_runtime)
    profile_route = profile.route(str(kind), service.info.routing)
    default_agent = (
        await service.runs_on_for(profile_route, user.login, str(kind))
        if explicit_default
        else (
            sticky_runtime
            if sticky_runtime and base_route.primary == sticky_runtime
            else await service.runs_on_for(base_route, user.login, str(kind))
        )
    )
    apply_thread_agent(service, thread, agent, default_agent=default_agent)
    text, removed = redact_secrets(said)
    await service.store.save_thread(thread)
    if resumed is None:
        message = ChatMessage(
            thread_id=thread.id, role="user", text=text, author=user.login
        )
        await service.store.add_message(message)
        await remember_said(
            service.store,
            user.login,
            text,
            repo=job.repo,
            number=job.number,
            where="review discussion",
            kind=SignalKind.REVIEW_DISCUSSION,
            action_kind=record.action.kind,
            message_id=message.id,
        )
    history = await service.store.list_messages(thread.id)
    head = pr.head_sha if is_pending else (record.action.head_sha or pr.head_sha)
    resume_work = agent is None or (
        explicit_default and default_agent == payload.runtime
    )
    workdir, default_branch = await _checkout(
        service, thread, record, pr, head, resume_work=resume_work
    )
    diff = await service.a.workspace.diff(workdir, f"origin/{default_branch}", head)
    own_format = owns_format(kind, profile, workdir)
    model = answer_model(kind)
    what, field = names(kind)
    lessons = await service.knowledge.review_lessons(job.repo, profile)
    prompt = "\n\n".join(
        part
        for part in [
            TALK.format(
                what=what,
                number=job.number,
                repo=job.repo,
                user=user.login,
                field=field,
                lessons_scope=REVIEW_LESSONS_SCOPE,
                public_language=profile.languages.public,
            ),
            # The reviewers' words come first: they are the task, and a CLI that
            # cuts a long prompt short keeps its start.
            "The conversation so far:\n"
            + (
                "\n".join(
                    f"{m.author or 'a reviewer'}: {m.text[:4_000]}"
                    if m.role == "user"
                    else f"you (the agent): {m.text[:4_000]}"
                    for m in history[-20:-1]
                )
                or "(this is the first message)"
            ),
            f"The newest message, from {user.login}, which you answer:\n{text}",
            *revision_blocks(
                kind=kind,
                profile=profile,
                skills_dir=service.info.skills_dir,
                workdir=workdir,
                reproduction=reproduction_block(
                    await reproduction_record(service.store, job.repo, job.number)
                ),
                lessons=lessons,
                pr=pr,
                head=head,
                default_branch=default_branch,
                payload=payload,
                draft_head=record.action.head_sha,
                reviewer=notes_block(
                    await load_notes(service.store, record.action.draft_for),
                    "reviews",
                )
                if record.action.draft_for
                else "",
            ),
            notes_block(await load_notes(service.store, user.login), "conversations"),
            reading_line(user.login) if door is not None else "",
            schema_hint(model.model_json_schema()),
            f"Answer the newest message, from {user.login}, above.",
        ]
        if part
    )
    route, resume = await turn_route(service, user.login, thread, base_route)
    route, resume = resumed_route(service, route, resumed, resume)
    fresh = prompt  # all a fresh run needs, when the CLI cannot resume
    if resumed is not None and resume:
        prompt = f"{RESUMED_TURN}\n\n{prompt}"
    run = new_id("run")
    token, door_env = await open_door(door, user.login)
    task = AgentTask(
        kind=kind,
        activity="review_talk",
        prompt=prompt,
        workdir=workdir,
        output_schema=model.model_json_schema(),
        skill_dirs=[service.info.skills_dir, *service.info.pack_skill_dirs],
        repo=job.repo,
        pr=job.number,
        job_id=run,
        requested_by=user.login,
        # The agent that wrote the review answers for it, before the person's own,
        # unless the reviewer explicitly switched back to their default agent.
        agent_chosen=bool(thread.agent)
        or resumed is not None
        or (
            not explicit_default
            and sticky_runtime is not None
            and route.primary == sticky_runtime
        ),
        untrusted_input=not await author_is_team(service.a.forge, profile, pr),
        resume_session=resume,
        fresh_prompt=fresh if resume else None,
        records_token=token,
        env=door_env,
    )
    thread.live_run = run
    await service.store.save_thread(thread)
    cut_off = False
    try:
        outcome = await (live or LiveTurns()).run(
            run, service.a.agents.run(task, route, model)
        )
        if isinstance(outcome, Stopped):
            return (await stopped_message(service, thread, run, outcome)).model_dump(
                mode="json"
            )
        result = outcome
    except asyncio.CancelledError:
        # The stopping service cut it off: it stays answering, for the next start.
        cut_off = service.closing.is_set()
        raise
    finally:
        if door is not None:
            door.revoke(token)
        if not cut_off:
            thread.live_run = None
            await service.store.save_thread(thread)
    if not result.ok or result.structured is None:
        await service.store.add_message(
            ChatMessage(
                thread_id=thread.id,
                role="assistant",
                text=f"The agent could not answer: {result.error or 'no answer'}",
                run_id=run,
                runtime=result.runtime,
            )
        )
        if result.error_kind == "limit":
            raise HTTPException(429, str(result.error))
        raise HTTPException(502, f"the agent failed: {result.error}")
    answer = model.model_validate(result.structured)
    keep_session(thread, result)
    await service.store.save_thread(thread)

    notes: list[str] = []
    if removed:
        notes.append(
            "I removed what looked like a credential from your message before reading it."
        )
    revised: list[str] = []
    new_payload = apply_revision(
        answer, payload, profile, pr, head, own_format, commentable(diff)
    )
    if new_payload is not None:
        proposal = await service.store.proposal_for_action(record.action.id)
        if proposal is not None and proposal.state == ProposalState.PENDING:
            try:
                await service.pipeline.save_edits(
                    proposal.id,
                    user.login,
                    new_payload,
                    head_sha=head if is_pending else None,
                )
                revised.append(record.action.id)
            except ValueError as e:
                notes.append(f"The revision could not be saved on the draft: {e}")
        elif posted is not None:
            revised.append(
                await _revise_posted(
                    service, user, record, revision, posted, new_payload, run
                )
            )
            if new_payload.get("comments") != payload.comments:
                notes.append(
                    "Comments already posted on lines of the diff stay as they are; "
                    "the revision changes the review's text."
                )
        else:
            notes.append(
                "The draft was already decided and not posted, so this revision is "
                "not saved."
            )
    for rev_action_id in revised:
        await schedule_pretranslate_stored_action(
            service, rev_action_id, requested_by=user.login
        )
    changes: list[str] = []
    if any(lesson.strip() for lesson in answer.lessons):
        saved = await save_lessons(
            service,
            user,
            job.repo,
            answer.lessons,
            auto_approve=False,
        )
        if saved is not None:
            changes.append(saved)
    jobs: list[str] = []
    if answer.reproduce and answer.reproduce.strip():
        repro_agent = thread.agent or (
            job.chosen_agent
            if not explicit_default
            and job.chosen_agent
            and result.runtime == job.chosen_agent
            else None
        )
        started, note = await _reproduce(
            service,
            user,
            profile,
            pr,
            answer.reproduce.strip(),
            record.action.id,
            agent=repro_agent,
        )
        jobs += [started] if started else []
        notes.append(note)
    message = ChatMessage(
        thread_id=thread.id,
        role="assistant",
        text="\n\n".join([answer.reply, *notes]),
        proposals=revised,
        changes=changes,
        jobs=jobs,
        run_id=run,
        runtime=result.runtime,
    )
    await service.store.add_message(message)
    return message.model_dump(mode="json")


async def _reproduce(
    service: Service,
    user: User,
    profile: RepoProfile,
    pr: PrSnapshot,
    focus: str,
    review: str,
    *,
    agent: str | None = None,
) -> tuple[str | None, str]:
    """Start a reproduction of ``pr`` for ``user``, as the Reproduce button does, on
    the test machine suited to ``focus`` (the reproduction chooses it), checking it;
    its record goes into ``review``, the draft the conversation is about, so a copy's
    run never changes the original, and on ``agent`` when the discussion or review
    selected one. Returns the request event's id (the jobs API resolves it) and a
    note for the reply."""
    if first_usable(service.machines, profile.labs, pr.repo, user.login) is None:
        return None, (
            "No test machine is in use for this repository, so no reproduction "
            "started; a maintainer turns one on in the repository's Test machines."
        )
    event = Event(
        kind=EventKind.DASHBOARD_COMMAND,
        repo=pr.repo,
        number=pr.number,
        sha=pr.head_sha,
        payload={
            "command": "reproduce",
            "by": user.login,
            "note": focus[:2_000],
            "review": review,
            **({"agent": agent} if agent else {}),
        },
        source="review-talk",
    )
    await service.bus.publish(event)
    return event.id, (
        f"Started a reproduction on the test machine suited to it, checking: "
        f"{focus[:500]} Its record is added to the review when it is done."
    )


async def _revise_posted(
    service: Service,
    user: User,
    record: ActionRecord,
    revision: ActionRecord | None,
    review_id: int,
    new_payload: dict[str, Any],
    run: str,
) -> str:
    """Draft the edit of a posted review, or update the edit already waiting, and
    return its action id. Whoever posted the review approves it, as GitHub lets only
    a review's author edit it."""
    update = posted_update(record, new_payload)
    if revision is not None:
        proposal = await service.store.proposal_for_action(revision.action.id)
        if proposal is not None and proposal.state == ProposalState.PENDING:
            await service.pipeline.save_edits(
                proposal.id, user.login, update.model_dump(mode="json")
            )
            return revision.action.id
    action = posted_update_action(
        record,
        new_payload,
        discriminator=f"talk:{run}",
        rationale=f"revise the review posted for {user.login} in the conversation",
        draft_for=user.login,
    )
    saved = await service.pipeline.submit(action, force_propose=True)
    return saved.action.id


_resuming: set[asyncio.Task[Any]] = set()
"""The turns taken up after a restart, running in the background."""


async def resume_cut_off(service: Service, app: Any, thread: ChatThread) -> bool:
    """Take up a conversation about a review or a change whose turn a restart cut
    off (``Service.turn_resumers``): its agent answers the last message again, in
    the session the turn had when one was kept, as the person who sent it; the
    message is not added again. ``False`` for any other conversation."""
    run = thread.live_run
    if not run or not thread.job_id:
        return False
    job = await service.store.get_job(thread.job_id)
    if job is None or job.playbook not in TALKS_ON or not job.repo:
        return False
    said = next(
        (
            m
            for m in reversed(await service.store.list_messages(thread.id))
            if m.role == "user"
        ),
        None,
    )
    if said is None or not said.author:
        return False
    kept: dict[str, Any] = {}
    for kind in ("fix", "review", "followup"):
        found = await service.store.get_state(agent_session_key(run, kind))
        if isinstance(found, dict) and found.get("session"):
            kept = found
            break
    resumed = Resumed(run=run, session=kept.get("session"), runtime=kept.get("runtime"))
    task = asyncio.create_task(
        _take_up(service, app, job, User(login=said.author), said.text, resumed),
        name=f"take-up-{run}",
    )
    _resuming.add(task)
    task.add_done_callback(_resuming.discard)
    return True


async def _take_up(
    service: Service, app: Any, job: Job, user: User, text: str, resumed: Resumed
) -> None:
    """Run the cut-off turn again (``resume_cut_off``); when it cannot, the
    conversation says so and takes the message again."""
    assert job.repo
    door = getattr(app.state, "records", None)
    live = getattr(app.state, "live_turns", None)
    lock = _turns.setdefault(thread_id_of(job), asyncio.Lock())
    try:
        async with lock:
            profile = await service.profiles.active(job.repo)
            pr = (
                await service.a.forge.get_pr(job.repo, job.number)
                if job.number is not None
                else None
            )
            if profile is None or (job.number is not None and pr is None):
                raise HTTPException(409, "the PR is not available now")
            if job.playbook in CHANGE_TALKS:
                record = await fix_draft(service, job)
                thread = await service.store.get_thread(thread_id_of(job))
                assert thread is not None
                route = _route(
                    service,
                    profile,
                    TaskKind.FIX,
                    record.action.payload.get("runtime") if record else None,
                )
                await fix_turn(
                    service,
                    user,
                    job,
                    thread,
                    record,
                    profile,
                    pr,
                    text,
                    route,
                    door,
                    live,
                    resumed=resumed,
                )
                return
            draft = await _draft(service, job)
            if draft is None or pr is None:
                raise HTTPException(409, "the review has no draft to talk about")
            await _turn(
                service,
                user,
                job,
                draft,
                profile,
                pr,
                text,
                door,
                live,
                resumed=resumed,
            )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        detail = e.detail if isinstance(e, HTTPException) else str(e)
        log.warning("could not take up %s: %s", resumed.run, detail)
        await service.store.add_message(
            ChatMessage(
                thread_id=thread_id_of(job),
                role="assistant",
                text="The service restarted while the agent was answering, and "
                f"taking the answer up again failed ({detail}). Send your message "
                "again.",
                run_id=resumed.run,
            )
        )
