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

"""Work a restart cut off goes on (design 4.10): the agent's session is kept while
its run is unfinished, and the job's next run resumes it on the same agent, in the
same session on the test machine."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.agents import (
    AgentEvent,
    AgentEventType,
    AgentResult,
    AgentTask,
    TaskKind,
)
from auto_maintainer.domain.progress import agent_session_key, job_workdir_key
from auto_maintainer.domain.records import Job, JobStatus
from auto_maintainer.testing.demo import build_demo
from auto_maintainer.web.app import create_app

REPO = "acme/widget"


@pytest.fixture
async def demo(tmp_path: Path):
    h = await build_demo(tmp_path)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    yield h, app
    await h.close()


@contextlib.asynccontextmanager
async def _as(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


async def test_an_unfinished_runs_session_is_kept_until_it_ends(demo) -> None:
    h, _ = demo
    task = AgentTask(
        kind=TaskKind.REVIEW, prompt="p", workdir=Path("/tmp"), job_id="job_1"
    )
    progress = h.service.progress
    key = agent_session_key("job_1", "review")
    await progress.observe(
        task,
        "antigravity",
        AgentEvent(type=AgentEventType.SESSION, data={"session": "s1"}),
    )
    saved = await h.store.get_state(key)
    assert saved and (saved["runtime"], saved["session"], saved["workdir"]) == (
        "antigravity",
        "s1",
        "/tmp",
    )
    await progress.observe(task, "antigravity", AgentEvent(type=AgentEventType.FINAL))
    assert not await h.store.get_state(key), "a run that ended leaves nothing to resume"


def _review(task: AgentTask) -> Any:
    return {"summary": "Fine.", "recommendation": "Ready"}


def _reviews(h: Any) -> list[AgentTask]:
    """The review agents' tasks, apart from revisions of their drafts."""
    return [
        t
        for t in h.runner.tasks
        if t.kind == "review" and "That reproduction has ended" not in t.prompt
    ]


async def _cut_off_review(h: Any, app: Any, runtime: str = "antigravity") -> str:
    """Ask for a review, and record that a restart cut off its agent's session."""
    async with _as(app, "maria") as maria:
        await maria.post("/api/reviews", json={"prs": [{"repo": REPO, "number": 42}]})
    await h.service.bus.drain()
    [job] = [
        j for j in await h.store.list_jobs([JobStatus.QUEUED]) if j.playbook == "review"
    ]
    await h.store.set_state(
        agent_session_key(job.id, "review"), {"runtime": runtime, "session": "s-before"}
    )
    return job.id


async def test_a_review_a_restart_cut_off_resumes_its_agent(demo) -> None:
    h, app = demo
    h.runner.on("review", _review)
    await _cut_off_review(h, app)
    await h.settle()
    [review] = _reviews(h)
    route = h.runner.routes[h.runner.tasks.index(review)]
    assert review.resume_session == "s-before" and route.primary == "antigravity"
    assert review.prompt.startswith("The service restarted while you were working")
    assert "Your session on the test machine is still open" in review.prompt
    assert "is yours while you work" in review.prompt, "the whole task follows"


async def test_an_agent_that_cannot_resume_starts_afresh(demo) -> None:
    h, app = demo

    def review(task: AgentTask) -> Any:
        if task.resume_session:
            return AgentResult(
                runtime="antigravity",
                ok=False,
                error="no such session",
                error_kind="other",
            )
        return _review(task)

    h.runner.on("review", review)
    await _cut_off_review(h, app)
    await h.settle()
    resumed, fresh = _reviews(h)
    assert resumed.resume_session == "s-before"
    assert fresh.resume_session is None
    assert fresh.prompt.startswith("An earlier agent worked on this task"), (
        "it looks at what the session's folders keep before repeating a step"
    )
    [job] = [j for j in await h.store.list_jobs() if j.playbook == "review"]
    assert job.status == "done"


async def test_resumed_prompt_reports_current_and_changed_workdir(demo) -> None:
    h, app = demo
    h.runner.on("review", _review)
    job_id = await _cut_off_review(h, app)
    await h.store.set_state(
        agent_session_key(job_id, "review"),
        {
            "runtime": "antigravity",
            "session": "s-before",
            "workdir": "/data/repos/acme/widget/pr-42-oldpath",
        },
    )
    await h.settle()
    [review] = _reviews(h)
    assert f"Your local working directory is now `{review.workdir}`" in review.prompt
    assert "/data/repos/acme/widget/pr-42-oldpath" in review.prompt


async def test_reproduction_keeps_and_reuses_workdir_across_restart(
    demo, tmp_path: Path
) -> None:
    """When the service stops mid-reproduction, the job keeps its local checkout
    worktree and remote lab session; on restart it reuses the exact same worktree
    path and releases both once the job finishes."""
    import asyncio

    h, app = demo
    started = asyncio.Event()
    gate = asyncio.Event()
    seen_workdirs: list[Path] = []
    call = 0

    async def repro_run(task: AgentTask, route: Any, output_model: Any = None) -> Any:
        nonlocal call
        call += 1
        seen_workdirs.append(Path(task.workdir))
        if call == 1:
            await h.store.set_state(
                agent_session_key(task.job_id or "", str(task.kind)),
                {
                    "runtime": "codex",
                    "session": "sess-repro-1",
                    "workdir": str(task.workdir),
                },
            )
            started.set()
            await gate.wait()
        return AgentResult(
            runtime="codex",
            ok=True,
            text="done",
            structured={"conclusion": "reproduced", "comment": "ok", "notes": ""},
        )

    # Give FakeWorkspace a unique path per fresh prepare (like GitWorkspace) so
    # reusing ``at`` with ``reuse=True`` is distinguishable from a fresh checkout.
    orig_prepare = h.service.a.workspace.prepare
    counter = 0

    async def unique_prepare(
        repo: str,
        number: int | None,
        sha: str,
        default_branch: str,
        at: Path | None = None,
        *,
        reuse: bool = False,
    ) -> Path:
        nonlocal counter
        if reuse and at is not None and Path(at).is_dir():
            return await orig_prepare(
                repo, number, sha, default_branch, at=at, reuse=True
            )
        counter += 1
        path = tmp_path / "ws" / f"pr-{number}-{counter}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    h.service.a.workspace.prepare = unique_prepare  # type: ignore[method-assign]
    h.service.a.agents.run = repro_run  # type: ignore[method-assign]

    async with _as(app, "maria") as maria:
        res = await maria.post(
            f"/api/prs/{REPO}/42/reproduce", json={"lab": "gpu-01", "note": "check"}
        )
        assert res.status_code == 200

    # Let the session open, then start the engine loop so the reproduction begins.
    await h.service.bus.drain()
    # Run the first round to submit lab.reproduce and open the session.
    jobs = await h.store.list_jobs([JobStatus.QUEUED])
    [repro_job] = [j for j in jobs if j.playbook == "reproduce"]
    await h.service.engine.run_job(repro_job)
    await h.service.actuator.drain()
    await h.service.bus.drain()

    # Now start the engine so the reproduction runs and blocks inside repro_run.
    h.service.engine.start()
    await asyncio.wait_for(started.wait(), 5)
    assert len(seen_workdirs) == 1
    first_dir = seen_workdirs[0]
    (first_dir / "marker.txt").write_text("kept")

    # Simulate a graceful service restart: Engine.stop() cancels running jobs.
    await h.service.engine.stop()
    assert first_dir not in h.service.a.workspace.released, (
        "workdir must not be released on service restart"
    )
    saved_wd = await h.store.get_state(job_workdir_key(repro_job.id))
    assert saved_wd and saved_wd["path"] == str(first_dir)
    runner = h.service.a.lab_runner
    assert runner is not None
    assert not runner.closed, "lab session stays open across restart"
    assert runner.stopped_processes, "remote processes are stopped while keeping folder"

    # Restart: requeued job runs again and reuses the exact same workdir.
    requeued = await h.store.get_job(repro_job.id)
    assert requeued is not None and requeued.status == JobStatus.QUEUED
    gate.set()
    await h.settle()

    assert len(seen_workdirs) == 2
    assert seen_workdirs[1] == first_dir, "restarted job reuses the exact workdir"
    assert (first_dir / "marker.txt").read_text() == "kept"
    assert first_dir in h.service.a.workspace.released, "released once finished"
    assert await h.store.get_state(job_workdir_key(repro_job.id)) is None
    assert runner.closed, "lab session closed once finished"


async def test_stopping_a_queued_job_releases_its_kept_workdir(demo) -> None:
    h, _ = demo
    now = h.clock.now()
    job = Job(
        id="job_kept_wd",
        playbook="reproduce",
        key="reproduce:acme/widget#42:stop",
        repo=REPO,
        number=42,
        pool="agent",
        status=JobStatus.QUEUED,
        created_at=now,
        updated_at=now,
    )
    await h.store.upsert_job(job)
    kept = Path("/data/repos/acme/widget/pr-42-kept")
    await h.store.set_state(
        job_workdir_key(job.id),
        {"path": str(kept), "repo": REPO, "number": 42, "sha": "a" * 40},
    )
    stopped = await h.service.engine.stop_job(job.id, "maria")
    assert stopped is not None and stopped.status == JobStatus.CANCELLED
    assert kept in h.service.a.workspace.released  # type: ignore[attr-defined]
    assert await h.store.get_state(job_workdir_key(job.id)) is None
