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
from auto_maintainer.domain.progress import (
    agent_session_key,
    job_instructions_key,
    job_workdir_key,
)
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


async def test_pausing_and_resuming_review_keeps_session_and_applies_lessons_and_steering(
    demo, tmp_path: Path
) -> None:
    """Pausing a running review keeps its worktree, agent session, lab session,
    and progress steps; steering while paused and adding a new repository lesson
    both take effect when the job resumes in the same session."""
    import asyncio

    h, app = demo
    started = asyncio.Event()
    gate = asyncio.Event()
    seen_tasks: list[AgentTask] = []
    call = 0

    async def review_run(task: AgentTask, route: Any, output_model: Any = None) -> Any:
        nonlocal call
        seen_tasks.append(task)
        if task.kind == TaskKind.REVIEW and output_model is None:
            call += 1
            if call == 1:
                await h.service.progress.observe(
                    task,
                    "codex",
                    AgentEvent(
                        type=AgentEventType.SESSION, data={"session": "sess-rev-1"}
                    ),
                )
                await h.service.progress.observe(
                    task,
                    "codex",
                    AgentEvent(
                        type=AgentEventType.MESSAGE, text="Analyzed core module."
                    ),
                )
                started.set()
                await gate.wait()
            return AgentResult(
                runtime="codex",
                ok=True,
                session="sess-rev-1",
                text="Reviewed with updated lessons and instructions.",
            )
        return AgentResult(
            runtime="codex",
            ok=True,
            session="sess-rev-1",
            text='{"summary": "Done.", "recommendation": "Ready"}',
            structured={"summary": "Done.", "recommendation": "Ready"},
        )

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
        path = tmp_path / "ws" / f"rev-{number}-{counter}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    h.service.a.workspace.prepare = unique_prepare  # type: ignore[method-assign]
    h.service.a.agents.run = review_run  # type: ignore[method-assign]

    async with _as(app, "maria") as maria:
        res = await maria.post(
            "/api/reviews", json={"prs": [{"repo": REPO, "number": 42}]}
        )
        assert res.status_code == 200

    await h.service.bus.drain()
    # First round opens the review's lab session.
    [rev_job] = [
        j for j in await h.store.list_jobs([JobStatus.QUEUED]) if j.playbook == "review"
    ]
    await h.service.engine.run_job(rev_job)
    await h.service.actuator.drain()
    await h.service.bus.drain()

    # Start engine so the review agent begins and blocks mid-analysis.
    h.service.engine.start()
    await asyncio.wait_for(started.wait(), 5)
    first_dir = Path(seen_tasks[0].workdir)
    (first_dir / "analysis.tmp").write_text("kept-progress")

    async with _as(app, "maria") as maria:
        paused = (await maria.post(f"/api/jobs/{rev_job.id}/pause")).json()
        assert paused["status"] == "paused"
        assert paused["error"] == "paused by maria"
        assert any(s["text"] == "Analyzed core module." for s in paused["steps"])
        assert any(s["text"] == "Paused by maria" for s in paused["steps"])

        # Workdir, agent session, and lab session stay intact; attempts not burned.
        stored = await h.store.get_job(rev_job.id)
        assert stored is not None and stored.attempts == 0
        assert first_dir not in h.service.a.workspace.released
        saved_sess = await h.store.get_state(agent_session_key(rev_job.id, "review"))
        assert saved_sess and saved_sess["session"] == "sess-rev-1"
        assert saved_sess.get("paused") is True
        runner = h.service.a.lab_runner
        assert runner is not None and not runner.closed and runner.stopped_processes

        # Add new repository lessons while paused.
        h.memory.files[f"repos/{REPO}/knowledge/agent_lessons.md"] = (
            "- Always check CUDA stream synchronization in dataloader workers."
        )
        h.memory.files[f"repos/{REPO}/knowledge/review_lessons.md"] = (
            "- Always mention missing rollback tests for migration changes."
        )

        # Steer via /steer AND via /talk while paused.
        steered = (
            await maria.post(
                f"/api/jobs/{rev_job.id}/steer",
                json={"text": "Skip redundant style nits."},
            )
        ).json()
        assert steered["delivered"] is False
        assert steered["instruction"]["text"] == "Skip redundant style nits."

        talk_state = (await maria.get(f"/api/jobs/{rev_job.id}/talk")).json()
        assert talk_state["paused"] is True and talk_state["can_steer"] is True
        talk_sent = (
            await maria.post(
                f"/api/jobs/{rev_job.id}/talk",
                json={"text": "Verify the new retry helper."},
            )
        ).json()
        assert talk_sent["while_running"] is True
        assert talk_sent["delivered"] is False

        # Resume with an optional instruction.
        gate.set()
        resumed = (
            await maria.post(
                f"/api/jobs/{rev_job.id}/resume",
                json={"instruction": "Focus on memory safety."},
            )
        ).json()
        assert resumed["status"] in ("queued", "running", "done")

    for _ in range(300):
        done = await h.store.get_job(rev_job.id)
        if done is not None and done.status == JobStatus.DONE:
            break
        await asyncio.sleep(0.02)
    await h.service.engine.stop()

    assert done is not None and done.status == JobStatus.DONE
    resumed_tasks = [
        t for t in seen_tasks[1:] if t.kind == TaskKind.REVIEW and t.resume_session
    ]
    assert resumed_tasks, seen_tasks
    resumed_task = resumed_tasks[0]
    assert resumed_task.resume_session == "sess-rev-1"
    assert Path(resumed_task.workdir) == first_dir
    assert (first_dir / "analysis.tmp").exists() or first_dir in (
        h.service.a.workspace.released
    )
    assert resumed_task.prompt.startswith(
        "This job was paused by a reviewer and has now been resumed."
    )
    assert "Skip redundant style nits." in resumed_task.prompt
    assert "Verify the new retry helper." in resumed_task.prompt
    assert "Focus on memory safety." in resumed_task.prompt
    assert "Always check CUDA stream synchronization" in resumed_task.prompt
    form_tasks = [
        t for t in seen_tasks if "Always mention missing rollback tests" in t.prompt
    ]
    assert form_tasks, "newly added review lessons apply when formatting the review"
    # Cleaned up on completion.
    assert first_dir in h.service.a.workspace.released
    assert runner.closed
    assert await h.store.get_state(job_instructions_key(rev_job.id)) is None
    assert await h.store.get_state(agent_session_key(rev_job.id, "review")) is None


async def test_failed_resume_preserves_live_and_queued_steering_on_fresh_fallback(
    demo,
) -> None:
    """When a paused job's CLI session cannot resume, the fresh fallback receives
    both previously live-delivered and newly queued steering instructions."""
    h, app = demo

    def review(task: AgentTask) -> Any:
        if task.resume_session:
            return AgentResult(
                runtime="antigravity",
                ok=False,
                error="session expired",
                error_kind="other",
            )
        return _review(task)

    h.runner.on("review", review)
    job_id = await _cut_off_review(h, app)
    await h.store.set_state(
        agent_session_key(job_id, "review"),
        {"runtime": "antigravity", "session": "s-before", "paused": True},
    )
    job = await h.store.get_job(job_id)
    assert job is not None
    # One instruction already delivered live earlier, one newly queued while paused.
    h.runner.listening_jobs[job_id] = 1
    first = await h.service.steer_job(job, "maria", "Earlier live rule.")
    assert first["delivered"] is True
    h.runner.listening_jobs[job_id] = 0
    second = await h.service.steer_job(job, "maria", "Paused follow-up rule.")
    assert second["delivered"] is False

    await h.settle()
    resumed, fresh = _reviews(h)
    # Resumed attempt gets only the undelivered instruction.
    assert "Paused follow-up rule." in resumed.prompt
    assert "Earlier live rule." not in resumed.prompt
    # Fresh fallback gets BOTH so nothing from the lost session is dropped.
    assert "Earlier live rule." in fresh.prompt
    assert "Paused follow-up rule." in fresh.prompt


async def test_pause_resume_steer_permissions_and_stopping_paused_job(demo) -> None:
    from auto_maintainer.domain.permissions import Permission

    h, app = demo
    h.forge.set_permission(REPO, "walt", Permission.WRITE)
    h.forge.set_permission(REPO, "bob", Permission.WRITE)

    async with _as(app, "walt") as walt:
        await walt.post("/api/reviews", json={"prs": [{"repo": REPO, "number": 42}]})
    await h.service.bus.drain()
    [job] = [
        j for j in await h.store.list_jobs([JobStatus.QUEUED]) if j.playbook == "review"
    ]
    kept = Path("/data/repos/acme/widget/pr-42-paused")
    await h.store.set_state(
        job_workdir_key(job.id),
        {"path": str(kept), "repo": REPO, "number": 42, "sha": "a" * 40},
    )

    # Another non-maintainer cannot pause, steer, or resume walt's job.
    async with _as(app, "bob") as bob:
        assert (await bob.post(f"/api/jobs/{job.id}/pause")).status_code == 403
        assert (
            await bob.post(f"/api/jobs/{job.id}/steer", json={"text": "hi"})
        ).status_code == 403
        assert (await bob.post(f"/api/jobs/{job.id}/resume")).status_code == 403

    async with _as(app, "walt") as walt:
        # Cannot resume before pausing.
        assert (await walt.post(f"/api/jobs/{job.id}/resume")).status_code == 409

        # Live steer when listening vs queued when not listening.
        h.runner.listening_jobs[job.id] = 1
        live = (
            await walt.post(f"/api/jobs/{job.id}/steer", json={"text": "Live steer"})
        ).json()
        assert live["delivered"] is True
        assert any("Live steer" in text for _, _, text in h.runner.told)
        h.runner.listening_jobs[job.id] = 0

        # Pause keeps workdir and instructions.
        paused = (await walt.post(f"/api/jobs/{job.id}/pause")).json()
        assert paused["status"] == "paused"
        assert kept not in h.service.a.workspace.released

        # Stopping a paused job cancels it and releases workdir + instructions.
        stopped = (await walt.post(f"/api/jobs/{job.id}/stop")).json()
        assert stopped["status"] == "cancelled"
        assert kept in h.service.a.workspace.released
        assert await h.store.get_state(job_workdir_key(job.id)) is None
        assert await h.store.get_state(job_instructions_key(job.id)) is None

        # Cannot pause or steer a finished/cancelled job.
        assert (await walt.post(f"/api/jobs/{job.id}/pause")).status_code == 409
        assert (
            await walt.post(f"/api/jobs/{job.id}/steer", json={"text": "too late"})
        ).status_code == 409


async def test_clean_disk_keeps_recent_paused_workdir_and_releases_expired(
    demo,
) -> None:
    from datetime import timedelta

    h, _ = demo
    now = h.clock.now()
    fresh_job = Job(
        id="job_paused_fresh",
        playbook="review",
        key="review:acme/widget#42:paused-fresh",
        repo=REPO,
        number=42,
        pool="agent",
        status=JobStatus.PAUSED,
        created_at=now,
        updated_at=now,
    )
    stale_job = Job(
        id="job_paused_stale",
        playbook="review",
        key="review:acme/widget#42:paused-stale",
        repo=REPO,
        number=42,
        pool="agent",
        status=JobStatus.PAUSED,
        created_at=now - timedelta(days=10),
        updated_at=now - timedelta(days=10),
    )
    await h.store.upsert_job(fresh_job)
    await h.store.upsert_job(stale_job)
    fresh_wd = Path("/data/repos/acme/widget/pr-42-fresh-paused")
    stale_wd = Path("/data/repos/acme/widget/pr-42-stale-paused")
    await h.store.set_state(
        job_workdir_key(fresh_job.id),
        {"path": str(fresh_wd), "repo": REPO, "number": 42, "sha": "a" * 40},
    )
    await h.store.set_state(
        job_workdir_key(stale_job.id),
        {"path": str(stale_wd), "repo": REPO, "number": 42, "sha": "b" * 40},
    )

    await h.service.clean_disk()

    assert fresh_wd not in h.service.a.workspace.released
    assert await h.store.get_state(job_workdir_key(fresh_job.id)) is not None
    assert stale_wd in h.service.a.workspace.released
    assert await h.store.get_state(job_workdir_key(stale_job.id)) is None
