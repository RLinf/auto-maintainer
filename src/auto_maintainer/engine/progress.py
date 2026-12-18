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

"""Each job's agent steps, kept while it runs and saved when an attempt ends, so the
dashboard can show what an agent is doing as it does it (design 5.13).

Steps of running jobs live in memory and reach dashboards through
``EventBus.notify`` at most once a second per job; each attempt's steps are then saved
in the store's state, where the steps of the last ``KEEP_JOBS`` jobs stay readable.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import OrderedDict
from typing import Any

from ..domain.agents import AgentEvent, AgentEventType, AgentTask
from ..domain.clock import Clock
from ..domain.events import Event, EventKind
from ..domain.labs import LabProgress
from ..domain.ports import Store
from ..domain.progress import (
    FINAL_OUTPUT_LIMIT,
    JobStep,
    agent_session_key,
    step_from_event,
    steps_key,
)
from ..domain.secrets import redact_secrets

MAX_STEPS = 300
"""Steps kept per job; the first ones (how it started) and the newest are kept."""
KEEP_JOBS = 500
"""Jobs whose steps stay in the store; older ones are cleared."""
NOTIFY_SECONDS = 1.0
OUTPUT_LINES = 40
"""Newest lines of a test machine's output kept on its step."""
_INDEX = "job-steps:index"
_INTERRUPTED_ERROR_KINDS = frozenset(
    {"quota", "transient", "timeout", "crash", "auth", "limit"}
)
"""Failure kinds where an interrupted agent session is preserved so a retry or manual
resume can continue from it instead of discarding the session id."""


def _key(job_id: str) -> str:
    return steps_key(job_id)


def _parse_steps(raw: Any) -> list[JobStep]:
    if not raw:
        return []
    out = []
    for item in raw:
        with contextlib.suppress(ValueError):
            out.append(JobStep.model_validate(item))
    return out


def _joined(text: str, more: str, limit: int = 4000) -> str:
    """``text`` followed by ``more``, redacted again (a credential can span chunks),
    keeping the last ``limit`` characters."""
    out, _ = redact_secrets(text + more)
    return out if len(out) <= limit else "…" + out[-(limit - 1) :]


class JobProgress:
    def __init__(self, store: Store, bus: Any, clock: Clock) -> None:
        self.store = store
        self.bus = bus
        self.clock = clock
        self._live: OrderedDict[str, list[JobStep]] = OrderedDict()
        self._jobs: dict[str, tuple[str | None, int | None]] = {}
        self._last_notice: dict[str, float] = {}
        self._revisions: dict[str, int] = {}
        self._pending: set[str] = set()
        self._lock = asyncio.Lock()

    async def observe(self, task: AgentTask, runtime: str, event: AgentEvent) -> None:
        """``ProgressObserver``: add the step ``event`` makes to the task's job, and
        keep the agent's session while its run is unfinished."""
        if not task.job_id:
            return
        key = agent_session_key(task.job_id, str(task.kind))
        if event.type == AgentEventType.SESSION:
            await self.store.set_state(
                key,
                {
                    "runtime": runtime,
                    "session": str(event.data.get("session") or ""),
                    "run": task.id,
                    "workdir": str(task.workdir),
                    "lab_session": bool(task.lab_session),
                    "at": self.clock.now().isoformat(),
                },
            )
            return
        if event.type == AgentEventType.FINAL:
            res = event.result
            if (
                res is not None
                and not res.ok
                and res.error_kind in _INTERRUPTED_ERROR_KINDS
            ):
                saved = await self.store.get_state(key)
                saved_dict = saved if isinstance(saved, dict) else {}
                sess_id = str(
                    res.session
                    or (
                        saved_dict.get("session")
                        if saved_dict.get("runtime") == runtime
                        else ""
                    )
                    or ""
                )
                err_text, _ = redact_secrets((res.error or "")[:500])
                if sess_id:
                    await self.store.set_state(
                        key,
                        {
                            **saved_dict,
                            "runtime": runtime,
                            "session": sess_id,
                            "account": res.account,
                            "run": task.id,
                            "workdir": str(task.workdir),
                            "lab_session": bool(task.lab_session),
                            "at": self.clock.now().isoformat(),
                            "interrupted": True,
                            "error_kind": res.error_kind,
                            "error": err_text,
                        },
                    )
                elif saved_dict.get("session"):
                    await self.store.set_state(
                        key,
                        {
                            **saved_dict,
                            "interrupted": True,
                            "error_kind": res.error_kind,
                            "error": err_text,
                        },
                    )
                else:
                    await self.store.set_state(key, None)
            else:
                await self.store.set_state(key, None)
        step = step_from_event(event, runtime, str(task.kind))
        if step is None:
            return
        step.at = self.clock.now()
        steps = self._live.get(task.job_id)
        if steps is None:
            steps = await self._saved(task.job_id)
            self._live[task.job_id] = steps
            while len(self._live) > 50:
                self._live.popitem(last=False)
        self._jobs[task.job_id] = (task.repo, task.pr)
        last = steps[-1] if steps else None
        if (
            last is not None
            and step.kind in ("message", "thinking")
            and last.kind == step.kind
            and last.runtime == step.runtime
        ):
            # CLIs that stream (ACP) send a message in many chunks: one step per message.
            last.text = _joined(last.text, step.text)
        else:
            step.text = _joined("", step.text)
            # The final message is redacted again here: a credential can span chunks.
            step.output = _joined("", step.output, FINAL_OUTPUT_LIMIT)
            steps.append(step)
        if len(steps) > MAX_STEPS:
            del steps[10 : len(steps) - (MAX_STEPS - 10)]
        if event.type == AgentEventType.FINAL:
            await self._save(task.job_id, steps)
            self.changed(task.job_id, task.repo, task.pr)
        else:
            self._throttled(task.job_id)

    async def note(
        self,
        job_id: str,
        repo: str | None,
        number: int | None,
        text: str,
        *,
        runtime: str = "service",
    ) -> None:
        """Record one live progress step for ``job_id`` outside an agent run (for
        example, while ``self_improve`` runs the test suite or linter)."""
        steps = self._live.get(job_id)
        if steps is None:
            steps = await self._saved(job_id)
            self._live[job_id] = steps
            while len(self._live) > 50:
                self._live.popitem(last=False)
        self._jobs[job_id] = (repo, number)
        steps.append(
            JobStep(
                kind="message",
                runtime=runtime,
                text=_joined("", text),
                at=self.clock.now(),
            )
        )
        if len(steps) > MAX_STEPS:
            del steps[10 : len(steps) - (MAX_STEPS - 10)]
        await self._save(job_id, steps)
        self.changed(job_id, repo, number)

    async def lab(
        self,
        job_id: str,
        repo: str,
        number: int | None,
        machine: str,
        progress: LabProgress,
    ) -> None:
        """Add what a run on a test machine does to the job that asked for it: a
        phase as a step of its own, and its output as one step per side that keeps
        the newest lines, so a long setup shows it is moving."""
        steps = self._live.get(job_id)
        if steps is None:
            steps = await self._saved(job_id)
            self._live[job_id] = steps
            while len(self._live) > 50:
                self._live.popitem(last=False)
        self._jobs[job_id] = (repo, number)
        now = self.clock.now()
        if progress.phase:
            text, _ = redact_secrets(progress.phase)
            steps.append(JobStep(kind="message", text=text, runtime=machine, at=now))
            await self._save(job_id, steps)
            self.changed(job_id, repo, number)
            return
        if not progress.line.strip():
            return
        title = f"{machine} · {progress.side}" if progress.side else machine
        line, _ = redact_secrets(progress.line[-2_000:])
        last = steps[-1] if steps else None
        if last is not None and last.kind == "output" and last.text == title:
            lines = [*last.detail.splitlines(), line][-OUTPUT_LINES:]
            last.detail = "\n".join(lines)
            last.at = now
        else:
            steps.append(
                JobStep(kind="output", text=title, detail=line, runtime=machine, at=now)
            )
        if len(steps) > MAX_STEPS:
            del steps[10 : len(steps) - (MAX_STEPS - 10)]
        self._throttled(job_id)

    async def steps(self, job_id: str) -> list[JobStep]:
        """The job's steps so far, oldest first."""
        live = self._live.get(job_id)
        return list(live) if live is not None else await self._saved(job_id)

    async def steps_many(self, job_ids: list[str]) -> dict[str, list[JobStep]]:
        """Each job's steps so far, reading saved ones from the store in one query."""
        out: dict[str, list[JobStep]] = {}
        missing: list[str] = []
        for job_id in job_ids:
            live = self._live.get(job_id)
            if live is not None:
                out[job_id] = list(live)
            else:
                missing.append(job_id)
        if missing:
            raw_map = await self.store.get_states([_key(jid) for jid in missing])
            for job_id in missing:
                out[job_id] = _parse_steps(raw_map.get(_key(job_id)))
        return out

    def revision(self, job_id: str) -> int:
        """How many times ``job_id``'s steps or status changed in this process: a view
        of the job built at one revision is current until it grows (``web/jobs.py``)."""
        return self._revisions.get(job_id, 0)

    def changed(self, job_id: str, repo: str | None, number: int | None) -> None:
        """Tell dashboards that the job changed (its steps or its status)."""
        self._revisions[job_id] = self._revisions.get(job_id, 0) + 1
        loop = asyncio.get_running_loop()
        self._last_notice[job_id] = loop.time()
        self._pending.discard(job_id)
        notify = getattr(self.bus, "notify", None)
        if notify is None:
            return
        notify(
            Event(
                kind=EventKind.JOB_PROGRESS,
                repo=repo,
                number=number,
                payload={"job": job_id},
            )
        )

    def _throttled(self, job_id: str) -> None:
        # Changed now, though dashboards hear of it within ``NOTIFY_SECONDS``.
        self._revisions[job_id] = self._revisions.get(job_id, 0) + 1
        loop = asyncio.get_running_loop()
        wait = self._last_notice.get(job_id, 0) + NOTIFY_SECONDS - loop.time()
        repo, number = self._jobs.get(job_id, (None, None))
        if wait <= 0:
            self.changed(job_id, repo, number)
        elif job_id not in self._pending:
            self._pending.add(job_id)
            loop.call_later(wait, self._late, job_id)

    def _late(self, job_id: str) -> None:
        if job_id in self._pending:
            repo, number = self._jobs.get(job_id, (None, None))
            self.changed(job_id, repo, number)

    async def _saved(self, job_id: str) -> list[JobStep]:
        return _parse_steps(await self.store.get_state(_key(job_id)))

    async def _save(self, job_id: str, steps: list[JobStep]) -> None:
        async with self._lock:
            await self.store.set_state(
                _key(job_id), [s.model_dump(mode="json") for s in steps]
            )
            index = [
                j for j in (await self.store.get_state(_INDEX) or []) if j != job_id
            ]
            index.append(job_id)
            for old in index[:-KEEP_JOBS]:
                await self.store.set_state(_key(old), None)
            await self.store.set_state(_INDEX, index[-KEEP_JOBS:])
