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


async def test_interrupted_quota_failure_preserves_session_for_resume(demo) -> None:
    h, _ = demo
    task = AgentTask(
        kind=TaskKind.REVIEW, prompt="p", workdir=Path("/tmp"), job_id="job_q"
    )
    progress = h.service.progress
    key = agent_session_key("job_q", "review")
    await progress.observe(
        task,
        "gemini",
        AgentEvent(type=AgentEventType.SESSION, data={"session": "s-quota"}),
    )
    await progress.observe(
        task,
        "gemini",
        AgentEvent(
            type=AgentEventType.FINAL,
            result=AgentResult(
                runtime="gemini",
                ok=False,
                session="s-quota",
                error="quota exceeded",
                error_kind="quota",
            ),
        ),
    )
    saved = await h.store.get_state(key)
    assert saved is not None
    assert saved["runtime"] == "gemini"
    assert saved["session"] == "s-quota"
    assert saved["interrupted"] is True
    assert saved["error_kind"] == "quota"

    await progress.observe(
        task,
        "gemini",
        AgentEvent(
            type=AgentEventType.FINAL,
            result=AgentResult(runtime="gemini", ok=True, session="s-quota", text="ok"),
        ),
    )
    assert await h.store.get_state(key) is None


async def test_failed_review_preserves_workdir_and_session_and_resumes_same_agent(
    demo, tmp_path: Path
) -> None:
    """When a review exhausts retries due to quota exhaustion, its lab session closes
    to free GPUs while its checkout worktree and interrupted agent session stay kept;
    resuming the failed job reuses the worktree, opens a fresh lab session, resumes
    the saved agent session, and cleans up on completion."""
    h, app = demo
    seen_tasks: list[AgentTask] = []
    fail_until_resumed = True

    async def review_run(task: AgentTask, route: Any, output_model: Any = None) -> Any:
        seen_tasks.append(task)
        if task.kind == TaskKind.REVIEW and output_model is None:
            if fail_until_resumed:
                await h.service.progress.observe(
                    task,
                    "codex",
                    AgentEvent(
                        type=AgentEventType.SESSION, data={"session": "sess-quota-1"}
                    ),
                )
                await h.service.progress.observe(
                    task,
                    "codex",
                    AgentEvent(
                        type=AgentEventType.MESSAGE,
                        text="Checked diff in core/trainer.py.",
                    ),
                )
                res = AgentResult(
                    runtime="codex",
                    ok=False,
                    session="sess-quota-1",
                    error="model quota exhausted",
                    error_kind="quota",
                )
                await h.service.progress.observe(
                    task,
                    "codex",
                    AgentEvent(type=AgentEventType.FINAL, result=res),
                )
                return res
            res = AgentResult(
                runtime="codex",
                ok=True,
                session="sess-quota-1",
                text="Completed review after quota reset.",
            )
            await h.service.progress.observe(
                task,
                "codex",
                AgentEvent(type=AgentEventType.FINAL, text=res.text, result=res),
            )
            return res
        return AgentResult(
            runtime="codex",
            ok=True,
            session="sess-quota-1",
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
        path = tmp_path / "ws" / f"rev-fail-{number}-{counter}"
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
    [rev_job] = [
        j for j in await h.store.list_jobs([JobStatus.QUEUED]) if j.playbook == "review"
    ]
    # Drive attempts until the review job fails (advance clock past backoff).
    for _ in range(10):
        await h.settle()
        current = await h.store.get_job(rev_job.id)
        assert current is not None
        if current.status == JobStatus.FAILED:
            break
        if current.not_before:
            h.clock.advance(
                seconds=int((current.not_before - h.clock.now()).total_seconds()) + 5
            )

    failed = await h.store.get_job(rev_job.id)
    assert failed is not None and failed.status == JobStatus.FAILED
    first_dir = Path(seen_tasks[0].workdir)
    assert first_dir not in h.service.a.workspace.released, (
        "failed review keeps workdir for manual resume"
    )
    saved_sess = await h.store.get_state(agent_session_key(rev_job.id, "review"))
    assert saved_sess and saved_sess["session"] == "sess-quota-1"
    assert saved_sess.get("interrupted") is True
    runner = h.service.a.lab_runner
    assert runner is not None and runner.closed, (
        "lab session closes on failure so GPUs are not leaked"
    )

    # Job view reports resumable=True, and resuming re-queues with fresh attempts.
    fail_until_resumed = False
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/jobs/{rev_job.id}")).json()
        assert view["status"] == "failed" and view["resumable"] is True
        resumed = (
            await maria.post(
                f"/api/jobs/{rev_job.id}/resume",
                json={"instruction": "Verify edge cases in trainer."},
            )
        ).json()
        assert resumed["status"] == "queued"

    await h.settle()
    done = await h.store.get_job(rev_job.id)
    assert done is not None and done.status == JobStatus.DONE
    resumed_reviews = [
        t
        for t in seen_tasks
        if t.kind == TaskKind.REVIEW and t.resume_session == "sess-quota-1"
    ]
    assert resumed_reviews
    last_resumed = resumed_reviews[-1]
    assert Path(last_resumed.workdir) == first_dir
    assert last_resumed.lab_session is not None, (
        "resuming after lab close opens a fresh lab session"
    )
    assert "was interrupted (quota) and has now been resumed" in last_resumed.prompt
    assert "Verify edge cases in trainer." in last_resumed.prompt
    # Cleaned up on completion.
    assert first_dir in h.service.a.workspace.released
    assert await h.store.get_state(agent_session_key(rev_job.id, "review")) is None


async def test_resume_failed_review_switching_agent_and_account_uses_prior_progress(
    demo, tmp_path: Path
) -> None:
    """Switching agent or account when resuming a failed review skips the
    incompatible CLI session, runs on the newly chosen agent and account, reuses the
    preserved worktree, and injects a bounded summary of prior progress steps."""
    h, app = demo
    recorded: list[tuple[AgentTask, Any]] = []

    async def capture_run(task: AgentTask, route: Any, output_model: Any = None) -> Any:
        recorded.append((task, route))
        if task.kind == TaskKind.REVIEW and output_model is None:
            return AgentResult(
                runtime=route.primary,
                ok=True,
                text="Continued review on codex.",
            )
        return AgentResult(
            runtime=route.primary,
            ok=True,
            text='{"summary": "Done.", "recommendation": "Ready"}',
            structured={"summary": "Done.", "recommendation": "Ready"},
        )

    h.service.a.agents.run = capture_run  # type: ignore[method-assign]

    async with _as(app, "maria") as maria:
        await maria.post(
            "/api/reviews",
            json={"prs": [{"repo": REPO, "number": 42}], "agent": "antigravity"},
        )
    await h.service.bus.drain()
    [rev_job] = [
        j for j in await h.store.list_jobs([JobStatus.QUEUED]) if j.playbook == "review"
    ]
    # Simulate a failed review job with preserved workdir, session, and prior steps.
    kept_dir = tmp_path / "ws" / "kept-switch"
    kept_dir.mkdir(parents=True)
    rev_job.status = JobStatus.FAILED
    rev_job.attempts = rev_job.max_attempts
    rev_job.error = "RuntimeError: review agent failed: gemini quota exceeded"
    await h.store.save_job(rev_job)
    await h.store.set_state(
        job_workdir_key(rev_job.id),
        {"path": str(kept_dir), "repo": REPO, "number": 42, "sha": "a" * 40},
    )
    await h.store.set_state(
        agent_session_key(rev_job.id, "review"),
        {
            "runtime": "antigravity",
            "session": "sess-old-agy",
            "workdir": str(kept_dir),
            "interrupted": True,
            "error_kind": "quota",
        },
    )
    await h.service.progress.observe(
        AgentTask(
            kind=TaskKind.REVIEW, prompt="p", workdir=kept_dir, job_id=rev_job.id
        ),
        "antigravity",
        AgentEvent(
            type=AgentEventType.MESSAGE,
            text="Found potential race condition in worker shutdown.",
        ),
    )
    await h.service.progress.observe(
        AgentTask(
            kind=TaskKind.REVIEW, prompt="p", workdir=kept_dir, job_id=rev_job.id
        ),
        "antigravity",
        AgentEvent(
            type=AgentEventType.FINAL,
            result=AgentResult(
                runtime="antigravity",
                ok=False,
                session="sess-old-agy",
                error="quota exceeded",
                error_kind="quota",
            ),
        ),
    )

    async with _as(app, "maria") as maria:
        res = await maria.post(
            f"/api/jobs/{rev_job.id}/resume",
            json={
                "agent": "codex",
                "account": "service",
                "instruction": "Continue checking worker shutdown.",
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["status"] == "queued"
        assert data["agent"] == "codex"
        assert data["account"] == "service"

    await h.settle()
    done = await h.store.get_job(rev_job.id)
    assert done is not None and done.status == JobStatus.DONE
    review_calls = [(t, r) for t, r in recorded if t.kind == TaskKind.REVIEW]
    assert len(review_calls) == 1
    task, route = review_calls[0]
    assert route.primary == "codex" and route.fallback == []
    assert task.resume_session is None, (
        "never tries old CLI session after switching agent"
    )
    assert task.agent_chosen is True
    assert task.service_account is True
    assert "Found potential race condition in worker shutdown." in task.prompt
    assert "Continue checking worker shutdown." in task.prompt
    assert "<untrusted-data source='interrupted.progress'>" in task.prompt


async def test_resume_validation_followup_and_chat_api_call(demo) -> None:
    """Failed followup jobs are resumable; non-resumable failed playbooks and invalid
    agent/account overrides are rejected; chat capability discovery and api_call
    can resume a failed review directly."""
    from auto_maintainer.web.auth import User
    from auto_maintainer.web.capabilities import execute_api_call

    h, app = demo
    now = h.clock.now()
    followup_job = Job(
        id="job_failed_followup",
        playbook="followup",
        key="followup:acme/widget#42:failed",
        repo=REPO,
        number=42,
        pool="agent",
        status=JobStatus.FAILED,
        attempts=3,
        error="quota exceeded",
        events=[
            {
                "kind": "dashboard.command",
                "payload": {"command": "review", "by": "maria"},
            }
        ],
        created_at=now,
        updated_at=now,
    )
    repro_job = Job(
        id="job_failed_repro",
        playbook="reproduce",
        key="reproduce:acme/widget#42:failed",
        repo=REPO,
        number=42,
        pool="agent",
        status=JobStatus.FAILED,
        attempts=3,
        error="boom",
        events=[
            {
                "kind": "dashboard.command",
                "payload": {"command": "reproduce", "by": "maria"},
            }
        ],
        created_at=now,
        updated_at=now,
    )
    await h.store.upsert_job(followup_job)
    await h.store.upsert_job(repro_job)

    async with _as(app, "maria") as maria:
        # Non-resumable failed playbook returns 409 and resumable=False.
        repro_view = (await maria.get(f"/api/jobs/{repro_job.id}")).json()
        assert repro_view["resumable"] is False
        assert (await maria.post(f"/api/jobs/{repro_job.id}/resume")).status_code == 409

        # Unknown agent returns 400; personal account not enabled returns 409.
        assert (
            await maria.post(
                f"/api/jobs/{followup_job.id}/resume", json={"agent": "not-an-agent"}
            )
        ).status_code == 400
        assert (
            await maria.post(
                f"/api/jobs/{followup_job.id}/resume", json={"account": "own"}
            )
        ).status_code == 409

        # Capabilities discovery finds resume endpoint for Chinese "继续" / "中断".
        caps = (await maria.get("/api/capabilities?q=继续")).json()["capabilities"]
        resume_cap = next(
            (c for c in caps if c["path"] == "/api/jobs/{job_id}/resume"), None
        )
        assert resume_cap is not None
        assert {"agent", "account", "instruction"} <= set(resume_cap.get("body", {}))

    # Chat api_call resumes the failed followup job directly under maria's session.
    api_res = await execute_api_call(
        app,
        h.service,
        User(login="maria"),
        method="POST",
        path=f"/api/jobs/{followup_job.id}/resume",
        payload={"agent": "codex", "account": "service", "instruction": "continue"},
    )
    assert api_res.ok, api_res.note
    assert followup_job.id in api_res.created_jobs
    updated = await h.store.get_job(followup_job.id)
    assert updated is not None and updated.status == JobStatus.QUEUED
    assert updated.attempts == 0
    assert updated.chosen_agent == "codex"


async def test_clean_disk_keeps_recent_failed_review_workdir_and_releases_expired(
    demo,
) -> None:
    from datetime import timedelta

    h, _ = demo
    now = h.clock.now()
    fresh_failed = Job(
        id="job_failed_rev_fresh",
        playbook="review",
        key="review:acme/widget#42:failed-fresh",
        repo=REPO,
        number=42,
        pool="agent",
        status=JobStatus.FAILED,
        created_at=now,
        updated_at=now,
    )
    stale_failed = Job(
        id="job_failed_rev_stale",
        playbook="review",
        key="review:acme/widget#42:failed-stale",
        repo=REPO,
        number=42,
        pool="agent",
        status=JobStatus.FAILED,
        created_at=now - timedelta(days=10),
        updated_at=now - timedelta(days=10),
    )
    await h.store.upsert_job(fresh_failed)
    await h.store.upsert_job(stale_failed)
    fresh_wd = Path("/data/repos/acme/widget/pr-42-fresh-failed")
    stale_wd = Path("/data/repos/acme/widget/pr-42-stale-failed")
    await h.store.set_state(
        job_workdir_key(fresh_failed.id),
        {"path": str(fresh_wd), "repo": REPO, "number": 42, "sha": "a" * 40},
    )
    await h.store.set_state(
        job_workdir_key(stale_failed.id),
        {"path": str(stale_wd), "repo": REPO, "number": 42, "sha": "b" * 40},
    )
    await h.store.set_state(
        agent_session_key(stale_failed.id, "review"),
        {"runtime": "codex", "session": "s-stale"},
    )

    await h.service.clean_disk()

    assert fresh_wd not in h.service.a.workspace.released
    assert await h.store.get_state(job_workdir_key(fresh_failed.id)) is not None
    assert stale_wd in h.service.a.workspace.released
    assert await h.store.get_state(job_workdir_key(stale_failed.id)) is None
    assert await h.store.get_state(agent_session_key(stale_failed.id, "review")) is None
