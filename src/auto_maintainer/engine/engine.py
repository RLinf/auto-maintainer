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

"""The engine (design 5.4): events become jobs; workers run playbooks; waits park jobs."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from ..actuator.pipeline import ActionPipeline
from ..domain.actions import ActionStatus
from ..domain.clock import Clock
from ..domain.events import Event, EventKind
from ..domain.ids import same_commit
from ..domain.ports import EventSink, Store
from ..domain.progress import AGENT_SESSION_PREFIX, RESUMABLE_PLAYBOOKS
from ..domain.records import Job, JobStatus, WaitSpec
from ..playbooks.base import Playbook, PlaybookContext, PlaybookResult
from ..playbooks.requests import SUPERSEDED_ON_PUSH, automatic
from ..profiles.service import ProfileService

log = logging.getLogger(__name__)

ContextFactory = Callable[[Job, Event], Awaitable[PlaybookContext]]

_ACTION_EVENTS = {
    EventKind.ACTION_EXECUTED,
    EventKind.ACTION_FAILED,
    EventKind.PROPOSAL_DECIDED,
}
"""Events about one action: a job waiting on action ids wakes only for those."""


class Engine:
    def __init__(
        self,
        store: Store,
        playbooks: list[Playbook],
        context: ContextFactory,
        pipeline: ActionPipeline,
        profiles: ProfileService,
        bus: EventSink,
        clock: Clock,
        pools: dict[str, int] | None = None,
        lease_seconds: int = 3900,
        serves: Callable[[str], bool] | None = None,
        on_job_ended: Callable[..., Awaitable[object]] | None = None,
        can_start: Callable[[Playbook, Event], Awaitable[bool]] | None = None,
    ) -> None:
        self.serves = serves or (lambda repo: True)
        self._on_job_ended = on_job_ended
        self._can_start = can_start
        self.store = store
        self.playbooks = {p.name: p for p in playbooks}
        self._context = context
        self.pipeline = pipeline
        self.profiles = profiles
        self.bus = bus
        self.clock = clock
        self.pools = dict(pools or {"io": 8, "agent": 3, "lab": 1, "quality": 2})
        for playbook in playbooks:
            # A pool the host's settings leave out still runs, one job at a time.
            self.pools.setdefault(playbook.pool, 1)
        self.lease_seconds = lease_seconds
        self._wake: dict[str, asyncio.Event] = {p: asyncio.Event() for p in self.pools}
        self._busy: dict[str, dict[bool, int]] = {}
        """Per pool, the jobs running now: asked for by a person (``True``), or the
        service's own (``False``)."""
        self._tasks: list[asyncio.Task[None]] = []
        self._running: set[asyncio.Task[None]] = set()
        self._job_tasks: dict[str, asyncio.Task[object]] = {}
        self._stopped: dict[str, str] = {}
        self._paused: dict[str, str] = {}
        self._ignore_wake: dict[str, set[str]] = {}
        """Event ids that must not wake specific jobs (events published from a job's
        own fresh PR read, which that job is already acting on)."""
        self._stopping = False
        """Set while the service stops: the jobs it cancels go back to the queue."""
        self.on_change: Callable[[Job], None] | None = None
        """Called whenever a job's status changes, for the dashboard."""

    # -- events → jobs ---------------------------------------------------------------

    async def handle_event(self, event: Event) -> list[Job]:
        """Wake waiting jobs that match ``event`` and start the playbooks it triggers."""
        if (
            event.kind == EventKind.PR_SYNCHRONIZED
            and event.repo
            and event.number
            and event.sha
        ):
            await self.pipeline.supersede_stale(event.repo, event.number, event.sha)
            await self._stop_outdated(event)
        if event.kind == EventKind.MEMORY_CHANGED:
            self.profiles.invalidate(event.repo)
        await self._wake_waiting(event)

        created: list[Job] = []
        if event.kind == EventKind.SCHEDULE_TICK and event.repo is None:
            name = event.payload.get("name")
            repos = [
                r.repo
                for r in await self.store.list_repos()
                if r.active and self.serves(r.repo)
            ]
            for playbook in self.playbooks.values():
                if name in playbook.tick_names:
                    for repo in repos:
                        created += await self._start(
                            playbook, event.model_copy(update={"repo": repo})
                        )
            return created
        for playbook in self.playbooks.values():
            if event.kind in playbook.triggers:
                created += await self._start(playbook, event)
        return created

    async def _stop_outdated(self, push: Event) -> None:
        """Stop the reviews, follow-ups, and reproductions nobody asked for that still
        work on an older commit of the PR ``push`` updated: the newer commit gets
        jobs of its own, and finishing the old ones only spends agents and test
        machines on a commit nobody will read about. Ones a person asked for go on."""
        assert push.sha
        for job in await self.store.list_jobs(
            [JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING],
            repo=push.repo,
            number=push.number,
            playbooks=list(SUPERSEDED_ON_PUSH),
        ):
            if not job.events:
                continue
            first = Event.model_validate(job.events[0])
            if (
                not automatic(first)
                or not first.sha
                or same_commit(first.sha, push.sha)
            ):
                continue
            await self.stop_job(job.id, f"a newer push ({push.sha[:7]})")

    async def _start(self, playbook: Playbook, event: Event) -> list[Job]:
        profile = None
        if event.repo:
            profile = await self.profiles.active(event.repo)
            record = await self.store.get_repo(event.repo)
            if playbook.needs_profile and (
                profile is None or record is None or not record.active
            ):
                return []
            if profile is not None and not profile.playbook_enabled(playbook.name):
                return []
        elif playbook.needs_profile:
            return []
        if not playbook.accepts(event, profile):
            return []
        if self._can_start is not None and not await self._can_start(playbook, event):
            return []
        job = Job(
            playbook=playbook.name,
            key=playbook.key(event),
            repo=event.repo,
            number=event.number,
            pool=playbook.pool,
            events=[event.model_dump(mode="json")],
            created_at=self.clock.now(),
            updated_at=self.clock.now(),
        )
        stored, new = await self.store.upsert_job(job)
        if new or stored.status == JobStatus.QUEUED:
            self._wake.setdefault(stored.pool, asyncio.Event()).set()
        return [stored] if new else []

    def ignore_wake(self, job_id: str, event_ids: list[str]) -> None:
        """Keep ``event_ids`` from waking ``job_id`` when they reach the bus."""
        for event_id in event_ids:
            self._ignore_wake.setdefault(event_id, set()).add(job_id)

    async def _wake_waiting(self, event: Event) -> None:
        ignored = self._ignore_wake.pop(event.id, None)
        for job in await self.store.list_jobs([JobStatus.WAITING]):
            if ignored and job.id in ignored:
                continue
            wait = job.wait
            if wait is None or event.kind not in wait.kinds:
                continue
            if event.kind in _ACTION_EVENTS and wait.action_ids:
                if event.payload.get("action_id") not in wait.action_ids:
                    continue
            elif wait.repo and (
                event.repo != wait.repo
                or (wait.number is not None and event.number != wait.number)
            ):
                continue
            job.events = (job.events + [event.model_dump(mode="json")])[-20:]
            job.status = JobStatus.QUEUED
            job.wait = None
            job.updated_at = self.clock.now()
            await self.store.save_job(job)
            self._wake.setdefault(job.pool, asyncio.Event()).set()

    # -- workers -----------------------------------------------------------------------

    async def recover(self) -> int:
        """Queue again the jobs a previous process left running, before this one
        starts: it stopped without putting them back (a crash, or a kill). The attempt
        they were on counts, so a job that keeps bringing the service down runs out of
        attempts. Returns how many it queued or, out of attempts, failed."""
        now = self.clock.now()
        left = await self.store.list_jobs([JobStatus.RUNNING], limit=100_000)
        for job in left:
            job.status = (
                JobStatus.QUEUED
                if job.attempts < job.max_attempts
                else JobStatus.FAILED
            )
            job.error = "the service stopped while it ran"
            job.lease_until = None
            job.updated_at = now
            if job.status == JobStatus.FAILED:
                await self._finish_terminal(job)
            else:
                await self.store.save_job(job)
        return len(left)

    def start(self) -> None:
        self._stopping = False
        for pool, size in self.pools.items():
            self._tasks.append(
                asyncio.create_task(self._pool_loop(pool, size), name=f"pool:{pool}")
            )

    @property
    def stopping(self) -> bool:
        """Whether the service is stopping: the jobs it cancels go back to the queue."""
        return self._stopping

    def keeping(self, job_id: str) -> bool:
        """Whether ``job_id`` keeps its checkout, agent session, and lab session when
        cancelled: either the service is stopping for a restart, or a person paused it."""
        return self._stopping or job_id in self._paused

    async def stop(self) -> None:
        """Stop working. Running jobs are cancelled and go back to the queue, so the
        next start (after a deploy, for example) runs them again at once."""
        self._stopping = True
        for task in self._tasks + list(self._running):
            task.cancel()
        for task in self._tasks + list(self._running):
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _pool_loop(self, pool: str, size: int) -> None:
        """Start the pool's queued jobs as slots free up, claiming a job only when it
        can start, so a job shown as running is running. ``self.pools[pool]`` slots
        (read on every turn, so the settings change it live) hold the jobs people
        asked for; the service's own jobs take only slots that nothing else holds. A
        person's request thus never waits behind the service's own work, and while
        that work finishes, more than ``size`` jobs can run."""
        wake = self._wake.setdefault(pool, asyncio.Event())
        busy = self._busy.setdefault(pool, {True: 0, False: 0})
        while True:
            wake.clear()
            size = max(1, self.pools.get(pool, size))
            started = 0
            for asked in (True, False):
                free = size - busy[True] - (busy[False] if not asked else 0)
                if free <= 0:
                    continue
                for job in await self.store.claim_jobs(
                    pool, free, self.lease_seconds, self.clock.now(), asked=asked
                ):
                    busy[asked] += 1
                    started += 1
                    task = asyncio.create_task(
                        self._guarded(job, busy, asked, wake),
                        name=f"job:{job.playbook}",
                    )
                    self._running.add(task)
                    task.add_done_callback(self._running.discard)
            if not started:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=5)

    async def _guarded(
        self, job: Job, busy: dict[bool, int], asked: bool, wake: asyncio.Event
    ) -> None:
        try:
            await self.run_job(job)
        finally:
            busy[asked] -= 1
            wake.set()

    def slots(self, pool: str) -> dict[str, int]:
        """How many jobs of ``pool`` run at once (``size``) and what runs now: jobs
        people asked for (``people``) and the service's own (``service``); ``free`` is
        the slots a person's request would start in now."""
        busy = self._busy.get(pool, {True: 0, False: 0})
        size = max(1, self.pools.get(pool, 1))
        return {
            "size": size,
            "people": busy[True],
            "service": busy[False],
            "free": max(0, size - busy[True]),
        }

    def resize(self, pool: str, size: int) -> None:
        """Run ``size`` jobs of ``pool`` at once from now on; running jobs go on."""
        self.pools[pool] = max(1, size)
        self._wake.setdefault(pool, asyncio.Event()).set()

    def _shown(self, job: Job) -> bool:
        """Whether dashboards hear of this change to ``job``. Work in the ``io`` pool
        (hygiene, scans, drift, the schedulers' ticks) is most of all jobs, and most
        of it ends with nothing to do: dashboards hear of it only when it ends having
        done something, so a reconcile pass over every open PR does not reload every
        open page."""
        playbook = self.playbooks.get(job.playbook)
        if playbook is None or playbook.pool != "io":
            return True
        return job.status in (JobStatus.DONE, JobStatus.FAILED) and not (
            job.result or {}
        ).get("skipped")

    def _changed(self, job: Job) -> None:
        if not self._shown(job):
            return
        if self.on_change is not None:
            try:
                self.on_change(job)
            except Exception:
                log.exception("job change listener failed")

    async def _mark_sessions_paused(self, job_id: str) -> None:
        """Mark any unfinished agent sessions saved for ``job_id`` as paused by a
        person so resume prompts distinguish a pause from a service restart."""
        for key, saved in (
            await self.store.get_states(prefix=f"{AGENT_SESSION_PREFIX}{job_id}:")
        ).items():
            if isinstance(saved, dict):
                await self.store.set_state(key, {**saved, "paused": True})

    async def pause_job(self, job_id: str, by: str) -> Job | None:
        """Pause a job without discarding its worktree, agent session, or lab session.
        A running job's agent process ends and its pool slot is freed; calling
        ``resume_job`` later queues it to pick up from the same session."""
        job = await self.store.get_job(job_id)
        if job is None or job.status in (
            JobStatus.PAUSED,
            JobStatus.DONE,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        ):
            return job
        task = self._job_tasks.get(job_id)
        if task is not None and not task.done():
            self._stopped.pop(job_id, None)
            self._paused[job_id] = by
            task.cancel()
            await asyncio.wait({task}, timeout=30)
            return await self.store.get_job(job_id)
        job.status = JobStatus.PAUSED
        job.error = f"paused by {by}"
        job.lease_until = None
        job.wait = None
        job.not_before = None
        job.updated_at = self.clock.now()
        await self._mark_sessions_paused(job.id)
        await self.store.save_job(job)
        self._changed(job)
        return job

    async def resume_job(
        self,
        job_id: str,
        by: str,
        *,
        agent: str | None = None,
        account: str | None = None,
    ) -> Job | None:
        """Queue a paused job—or a failed review/follow-up job—to run again,
        keeping its saved worktree, agent session, and any appended steering
        instructions, and optionally switching its agent or account."""
        job = await self.store.get_job(job_id)
        if job is None:
            return None
        resumable = job.status == JobStatus.PAUSED or (
            job.status == JobStatus.FAILED and job.playbook in RESUMABLE_PLAYBOOKS
        )
        if not resumable:
            return job
        prev_status = job.status
        if job.events and isinstance(job.events[0], dict):
            first = dict(job.events[0])
            payload = dict(first.get("payload") or {})
        else:
            first = {"kind": EventKind.DASHBOARD_COMMAND.value, "payload": {}}
            payload = {}
        old_agent = payload.get("agent")
        old_account = payload.get("resume_account")
        payload["resume_count"] = int(payload.get("resume_count") or 0) + 1
        payload["resumed_by"] = by
        payload["resumed_from"] = prev_status.value
        switched_agent = False
        if agent is not None:
            if agent == "":
                payload.pop("agent", None)
                switched_agent = bool(old_agent)
            else:
                payload["agent"] = agent
                switched_agent = old_agent != agent
            if account is None and switched_agent:
                payload.pop("resume_account", None)
        switched_account = False
        if account is not None:
            if account == "default":
                payload.pop("resume_account", None)
                switched_account = old_account is not None
            else:
                payload["resume_account"] = account
                switched_account = old_account != account
        first["payload"] = payload
        job.events = [first, *job.events[1:]] if job.events else [first]

        for key, saved in (
            await self.store.get_states(prefix=f"{AGENT_SESSION_PREFIX}{job.id}:")
        ).items():
            if not isinstance(saved, dict):
                continue
            saved_runtime = str(saved.get("runtime") or "")
            saved_account = saved.get("account")
            incompatible = bool(
                (agent and saved_runtime and saved_runtime != agent)
                or (account == "service" and saved_account is not None)
                or (account == "own" and str(saved_account or "").lower() != by.lower())
                or (switched_account and account in ("service", "own"))
                or (
                    saved_account is not None
                    and str(saved_account).lower() != by.lower()
                )
            )
            if incompatible and not saved.get("session_incompatible"):
                await self.store.set_state(key, {**saved, "session_incompatible": True})

        job.status = JobStatus.QUEUED
        job.error = None
        job.lease_until = None
        job.wait = None
        job.not_before = None
        job.attempts = (
            0
            if prev_status == JobStatus.FAILED
            else min(job.attempts, max(0, job.max_attempts - 1))
        )
        job.updated_at = self.clock.now()
        await self.store.save_job(job)
        self._wake.setdefault(job.pool, asyncio.Event()).set()
        self._changed(job)
        return job

    async def stop_job(self, job_id: str, by: str) -> Job | None:
        """Stop a job that has not finished: cancel it if it runs (its agent process
        ends and its checkout is released), otherwise mark it cancelled. Returns the
        job as it is afterwards, or ``None`` when there is no such job."""
        job = await self.store.get_job(job_id)
        if job is None or job.status in (
            JobStatus.DONE,
            JobStatus.FAILED,
            JobStatus.CANCELLED,
        ):
            return job
        task = self._job_tasks.get(job_id)
        if task is not None and not task.done():
            self._paused.pop(job_id, None)
            self._stopped[job_id] = by
            task.cancel()
            await asyncio.wait({task}, timeout=30)
            await self._release_job(job_id)
            return await self.store.get_job(job_id)
        job.status = JobStatus.CANCELLED
        job.error = f"stopped by {by}"
        job.lease_until = None
        job.wait = None
        job.updated_at = self.clock.now()
        await self._finish_terminal(job)
        self._changed(job)
        return job

    async def _release_job(self, job_id: str, *, keep_resume: bool = False) -> None:
        """Close any lab sessions still open for a job that ended, and release
        its kept worktree and resume state unless ``keep_resume`` preserves them."""
        if self._on_job_ended is None:
            return
        try:
            await self._on_job_ended(job_id, keep_resume=keep_resume)
        except Exception:
            log.exception("releasing lab sessions for ended job %s failed", job_id)

    async def _finish_terminal(self, job: Job) -> None:
        """Release a terminal job's resources before saving its terminal status,
        completing both even if ``Engine.stop`` cancels the worker task. Failed
        review and follow-up jobs close lab sessions immediately but preserve their
        worktree, agent session, and steering instructions for manual resume."""
        keep_resume = (
            job.status == JobStatus.FAILED and job.playbook in RESUMABLE_PLAYBOOKS
        )

        async def _work() -> None:
            await self._release_job(job.id, keep_resume=keep_resume)
            await self.store.save_job(job)

        work = asyncio.ensure_future(_work())
        cancelled = False
        while True:
            try:
                await asyncio.shield(work)
                break
            except asyncio.CancelledError:
                cancelled = True
                current = asyncio.current_task()
                if current is not None:
                    current.uncancel()
        if cancelled:
            raise asyncio.CancelledError

    async def run_job(self, job: Job) -> PlaybookResult | None:
        current = asyncio.current_task()
        if current is not None:
            self._job_tasks[job.id] = current
        try:
            return await self._run_job(job)
        except asyncio.CancelledError:
            paused_by = self._paused.pop(job.id, None)
            by = self._stopped.pop(job.id, None)
            if job.status in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
                if paused_by is not None or by is not None:
                    if current is not None:
                        current.uncancel()
                    return None
                raise
            if paused_by is not None:
                if current is not None:
                    current.uncancel()
                job.status = JobStatus.PAUSED
                job.attempts = max(0, job.attempts - 1)
                job.error = f"paused by {paused_by}"
                job.lease_until = None
                job.wait = None
                job.not_before = None
                job.updated_at = self.clock.now()
                await self._mark_sessions_paused(job.id)
                await self.store.save_job(job)
                self._changed(job)
                return None
            if by is None:
                if self._stopping:
                    await self._requeue_for_restart(job)
                raise
            if current is not None:
                current.uncancel()
            job.status = JobStatus.CANCELLED
            job.error = f"stopped by {by}"
            job.lease_until = None
            job.updated_at = self.clock.now()
            await self._finish_terminal(job)
            self._changed(job)
            return None
        finally:
            self._job_tasks.pop(job.id, None)

    async def _requeue_for_restart(self, job: Job) -> None:
        """Put a job the service stopped back in the queue, without counting the
        attempt the stop ended: it runs again, from fresh reads, once the service is
        back."""
        current = await self.store.get_job(job.id) or job
        if current.status != JobStatus.RUNNING:
            return
        current.status = JobStatus.QUEUED
        current.attempts = max(0, current.attempts - 1)
        current.lease_until = None
        current.error = None
        current.updated_at = self.clock.now()
        await self.store.save_job(current)

    async def _run_job(self, job: Job) -> PlaybookResult | None:
        self._changed(job)
        playbook = self.playbooks.get(job.playbook)
        if playbook is None:
            job.status, job.error = JobStatus.FAILED, f"unknown playbook {job.playbook}"
            await self.store.save_job(job)
            return None
        event = (
            Event.model_validate(job.events[-1])
            if job.events
            else Event(kind=EventKind.SCHEDULE_TICK)
        )
        try:
            ctx = await self._context(job, event)
            result = await playbook.run(ctx, event)
        except Exception as e:
            log.exception("playbook %s failed on %s", job.playbook, job.key)
            job.error = f"{type(e).__name__}: {e}"
            if job.attempts < job.max_attempts:
                job.status = JobStatus.QUEUED
                job.not_before = self.clock.now() + timedelta(
                    seconds=30 * 2**job.attempts
                )
            else:
                job.status = JobStatus.FAILED
            job.lease_until = None
            job.updated_at = self.clock.now()
            if job.status == JobStatus.FAILED:
                await self._finish_terminal(job)
            else:
                await self.store.save_job(job)
            self._changed(job)
            await self._finished(job)
            return None

        submitted = {}
        for action in result.actions:
            action.provenance.job_id = job.id
            action.provenance.playbook = job.playbook
            submitted[action.id] = await self.pipeline.submit(action)
        for signal in result.signals:
            await self.store.add_signal(signal)
        now = self.clock.now()
        job.result = result.result or None
        job.error = result.failed
        job.lease_until = None
        job.updated_at = now
        # An action the job waits for that the policy shadowed or denied at once sends
        # no event: the job runs again now and finds out.
        settled = (
            result.wait is not None
            and bool(result.wait.action_ids)
            and all(
                (r := submitted.get(a)) is not None
                and r.status in (ActionStatus.SHADOWED, ActionStatus.DENIED)
                for a in result.wait.action_ids
            )
        )
        if result.failed is not None:
            job.status = JobStatus.FAILED
        elif settled:
            job.status = JobStatus.QUEUED
            job.not_before = now
        elif result.wait is not None:
            job.status = JobStatus.WAITING
            job.attempts = 0
            job.wait = WaitSpec(
                kinds=result.wait.kinds,
                repo=job.repo,
                number=job.number,
                action_ids=result.wait.action_ids,
                deadline=now + timedelta(seconds=result.wait.seconds),
                reason=result.wait.reason,
            )
        elif result.retry_after is not None:
            job.status = JobStatus.QUEUED
            job.attempts = 0
            job.not_before = now + timedelta(seconds=result.retry_after)
        else:
            job.status = JobStatus.DONE
        if job.status in (JobStatus.DONE, JobStatus.FAILED):
            await self._finish_terminal(job)
        else:
            await self.store.save_job(job)
        self._changed(job)
        for e in result.events:
            await self.bus.publish(e)
        await self._finished(job)
        return result

    async def _finished(self, job: Job) -> None:
        """Tell the playbooks that ``job`` ended for good, done or failed."""
        if job.status not in (JobStatus.DONE, JobStatus.FAILED) or not self._shown(job):
            return
        await self.bus.publish(
            Event(
                kind=EventKind.JOB_FINISHED,
                repo=job.repo,
                number=job.number,
                payload={
                    "job": job.id,
                    "playbook": job.playbook,
                    "status": job.status.value,
                },
                source="engine",
            )
        )

    async def tick(self) -> None:
        """Requeue expired leases and wake jobs whose wait deadline passed."""
        now = self.clock.now()
        await self.store.requeue_expired(now)
        for job in await self.store.list_jobs([JobStatus.WAITING]):
            if job.wait and job.wait.deadline <= now:
                timeout = Event(
                    kind=EventKind.JOB_TIMEOUT,
                    repo=job.repo,
                    number=job.number,
                    payload={"reason": job.wait.reason},
                )
                job.events = (job.events + [timeout.model_dump(mode="json")])[-20:]
                job.status = JobStatus.QUEUED
                job.wait = None
                job.updated_at = now
                await self.store.save_job(job)
                self._wake.setdefault(job.pool, asyncio.Event()).set()

    async def run_until_idle(self, max_rounds: int = 50) -> int:
        """Run queued jobs inline until none are left; for tests and ``am`` one-shot commands."""
        ran = 0
        for _ in range(max_rounds):
            progressed = False
            for pool in self.pools:
                for job in await self.store.claim_jobs(
                    pool, 100, self.lease_seconds, self.clock.now()
                ):
                    await self.run_job(job)
                    ran += 1
                    progressed = True
            drain = getattr(self.bus, "drain", None)
            if drain:
                await drain()
            actuator_drain = getattr(self.pipeline.actuator, "drain", None)
            if actuator_drain:
                await actuator_drain()
                if drain:
                    await drain()
            if not progressed:
                break
        return ran
