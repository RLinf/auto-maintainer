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

"""What a session leaves on a test machine (``labs/executor.py``): nothing it started
outlives it, its PR's lasting folder does, and the sweep removes what older sessions
left behind."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from auto_maintainer.domain.actions import LabReproducePayload
from auto_maintainer.domain.clock import FixedClock
from auto_maintainer.domain.ports import CommandResult
from auto_maintainer.domain.profile import LabBinding
from auto_maintainer.domain.settings import LabMachine
from auto_maintainer.labs.executor import LabExecutor, tar_base64
from auto_maintainer.labs.hosts import LocalLabHost
from auto_maintainer.testing.fakes import FakeLabHost

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="reads /proc"
)


def _tagged(value: str) -> list[int]:
    """The processes whose environment carries ``value``."""
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/environ", "rb") as f:
                if value.encode() in f.read().split(b"\0"):
                    found.append(int(entry))
        except OSError:
            continue
    return found


def _in_folder(folder: str) -> list[int]:
    """The processes whose working directory is in ``folder``."""
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            cwd = os.readlink(f"/proc/{entry}/cwd")
        except OSError:
            continue
        if cwd == folder or cwd.startswith(folder + "/"):
            found.append(int(entry))
    return found


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(") ")[1][0] != "Z"
    except OSError:
        return False


async def test_closing_a_session_stops_what_it_left_running(tmp_path: Path) -> None:
    from auto_maintainer.store.sqlite import SqliteStore

    store = await SqliteStore.open(tmp_path / "am.db")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.configure({"local": LabMachine(workdir=str(tmp_path / "work"))})
    labs.hosts["local"] = LocalLabHost("local")
    source = tmp_path / "src"
    source.mkdir()
    (source / "README").write_text("x")
    opened = await labs.open_session(
        LabReproducePayload(lab="local", summary="s", sides=["head"]),
        "acme/widget",
        7,
        {"head": tar_base64(str(source), ["README"])},
        "act_abcdef12",
        binding=LabBinding(),
    )
    session = opened["session"]
    token = labs.session_token(session)
    assert token
    # A server left in the background, and one that clears its environment but
    # runs in the session's folder.
    ran = await labs.run_in_session(
        token,
        "nohup sleep 300 >/dev/null 2>&1 & "
        "env -i nohup sleep 301 >/dev/null 2>&1 & echo started",
    )
    assert ran["exit_code"] == 0
    await asyncio.sleep(0.3)
    tagged = _tagged(f"AM_LAB_RUN={session}")
    assert tagged, "what the session started carries its id"
    run_dir = str(tmp_path / "work" / "acme__widget-7-abcdef12")
    in_folder = [p for p in _in_folder(run_dir) if p not in tagged]
    assert in_folder, "the one that cleared its environment runs in the folder"
    keep = tmp_path / "work" / "keep" / "acme__widget-7"
    assert (keep / ".last_used").exists(), "the PR's lasting folder is made"
    (keep / "venv").mkdir()

    await labs.close_session(session)
    await asyncio.sleep(0.2)
    assert not any(_alive(p) for p in tagged + in_folder), "nothing outlives it"
    assert not Path(run_dir).exists()
    assert (keep / "venv").is_dir(), "the lasting folder stays for the next session"


async def test_the_sweep_removes_only_what_no_session_claims(tmp_path: Path) -> None:
    from auto_maintainer.store.sqlite import SqliteStore

    store = await SqliteStore.open(tmp_path / "am.db")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.configure({"gpu-01": LabMachine(workdir="/data/am")})
    host = FakeLabHost("gpu-01")
    labs.hosts["gpu-01"] = host
    day = 86400
    host.results = [
        CommandResult(
            exit_code=0,
            stdout="\n".join(
                [
                    f"R acme__widget-3-aaaaaaaa {2 * day}",  # left over: removed
                    "R acme__widget-4-bbbbbbbb 600",  # young: may be another's
                    f"R venvs {30 * day}",  # not a session's folder
                    f"R keep {30 * day}",
                    "K acme__widget-5 3600",  # its PR closed: removed
                    "K acme__widget-6 3600",  # open and used lately: stays
                    f"K acme__widget-8 {8 * day}",  # unused a week: removed
                    f"P 4242 {2 * day} lab_gone",  # a gone session's server
                    "P 4343 60 lab_other",  # young: stays
                ]
            ),
        )
    ]

    async def still_open(repo: str, number: int) -> bool:
        return number != 5

    assert await labs.sweep(still_open) == 4
    ran = [c for c, _, _ in host.commands[1:]]
    assert ran[0].endswith("rm -rf /data/am/acme__widget-3-aaaaaaaa")
    assert "kill -TERM" in ran[0], "what ran in the folder is stopped first"
    assert ran[1] == "rm -rf /data/am/keep/acme__widget-5"
    assert ran[2] == "rm -rf /data/am/keep/acme__widget-8"
    assert ran[3].startswith("kill -KILL 4242")
    assert len(ran) == 4


async def test_closing_stops_descendants_cmdline_matches_and_respawners(
    tmp_path: Path,
) -> None:
    """``STOP`` catches descendants that clear their env and cwd, processes referencing
    the run folder in cmdline, and workers respawned during the SIGTERM grace window."""
    from auto_maintainer.store.sqlite import SqliteStore

    store = await SqliteStore.open(tmp_path / "am.db")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.configure({"local": LabMachine(workdir=str(tmp_path / "work"))})
    labs.hosts["local"] = LocalLabHost("local")
    source = tmp_path / "src"
    source.mkdir()
    (source / "README").write_text("x")
    try:
        opened = await labs.open_session(
            LabReproducePayload(lab="local", summary="s", sides=["head"]),
            "acme/widget",
            8,
            {"head": tar_base64(str(source), ["README"])},
            "act_tree0001",
            binding=LabBinding(),
        )
        session = opened["session"]
        token = labs.session_token(session)
        assert token
        run_dir = tmp_path / "work" / "acme__widget-8-tree0001"
        pids_file = tmp_path / "pids.txt"
        # 1) Parent with AM_LAB_RUN spawns a descendant that clears env and cds to /tmp.
        # 2) Detached process in /tmp with cleared env referencing run_dir in cmdline.
        # 3) Stubborn supervisor trapping SIGTERM and spawning a new child when signalled.
        script = f"""
python3 -c '
import os, signal, subprocess, sys, time
run_dir = sys.argv[1]
pids_file = sys.argv[2]
desc = subprocess.Popen(
    ["sleep", "300"],
    cwd="/tmp",
    env={{"PATH": "/usr/bin:/bin"}},
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
cmd_only = subprocess.Popen(
    ["python3", "-c", "import time; time.sleep(300)", run_dir + "/head/worker.py"],
    cwd="/tmp",
    env={{"PATH": "/usr/bin:/bin"}},
    start_new_session=True,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
respawned = []
def on_term(signum, frame):
    p = subprocess.Popen(
        ["sleep", "300"],
        cwd="/tmp",
        env={{"PATH": "/usr/bin:/bin"}},
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    respawned.append(p.pid)
    with open(pids_file, "a") as f:
        f.write(f"respawn={{p.pid}}\\n")
signal.signal(signal.SIGTERM, on_term)
with open(pids_file, "w") as f:
    f.write(f"sup={{os.getpid()}}\\ndesc={{desc.pid}}\\ncmd={{cmd_only.pid}}\\n")
while True:
    time.sleep(1)
' "{run_dir}" "{pids_file}" >/dev/null 2>&1 &
echo launched
"""
        ran = await labs.run_in_session(token, script)
        assert ran["exit_code"] == 0
        for _ in range(50):
            if pids_file.exists() and "cmd=" in pids_file.read_text():
                break
            await asyncio.sleep(0.1)
        assert pids_file.exists()

        await labs.close_session(session)
        await asyncio.sleep(0.2)
        recorded: dict[str, int] = {}
        for line in pids_file.read_text().splitlines():
            k, _, v = line.partition("=")
            if v.isdigit():
                recorded[k] = int(v)
        assert {"sup", "desc", "cmd", "respawn"} <= set(recorded)
        for label, pid in recorded.items():
            assert not _alive(pid), f"{label} ({pid}) survived close_session"
        assert not run_dir.exists()
    finally:
        await store.close()


async def test_timed_out_command_stops_its_own_tree_without_closing_session(
    tmp_path: Path,
) -> None:
    """When one command times out, its remote process tree (``AM_LAB_CMD``) is stopped
    immediately while earlier background processes and the session remain open."""
    from auto_maintainer.store.sqlite import SqliteStore

    store = await SqliteStore.open(tmp_path / "am.db")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.configure({"local": LabMachine(workdir=str(tmp_path / "work"))})
    labs.hosts["local"] = LocalLabHost("local")
    source = tmp_path / "src"
    source.mkdir()
    (source / "README").write_text("x")
    try:
        opened = await labs.open_session(
            LabReproducePayload(lab="local", summary="s", sides=["head"]),
            "acme/widget",
            9,
            {"head": tar_base64(str(source), ["README"])},
            "act_tout0001",
            binding=LabBinding(),
        )
        session = opened["session"]
        token = labs.session_token(session)
        assert token
        kept_file = tmp_path / "kept.pid"
        timed_file = tmp_path / "timed.pid"
        r1 = await labs.run_in_session(
            token, f"nohup sleep 300 >/dev/null 2>&1 & echo $! > {kept_file}; echo ok"
        )
        assert r1["exit_code"] == 0
        kept_pid = int(kept_file.read_text().strip())
        assert _alive(kept_pid)

        r2 = await labs.run_in_session(
            token,
            f"setsid sleep 300 </dev/null >/dev/null 2>&1 & echo $! > {timed_file}; sleep 30",
            timeout_seconds=1,
        )
        assert r2["timed_out"] is True
        timed_pid = int(timed_file.read_text().strip())
        await asyncio.sleep(0.2)
        assert not _alive(timed_pid), "timed-out command's child was stopped"
        assert _alive(kept_pid), "earlier command's process survives until close"
        assert labs.session_token(session) == token

        await labs.stop_session_processes(session)
        await asyncio.sleep(0.2)
        assert not _alive(kept_pid), "stop_session_processes stops session processes"
        assert labs.session_token(session) == token, "session folder stays open"
        await labs.close_session(session)
    finally:
        await store.close()


async def test_client_disconnect_cancels_command_and_stops_remote_processes(
    tmp_path: Path,
) -> None:
    """When the agent's ``lab`` client disconnects mid-command, the server cancels
    the running command and stops its remote process tree."""
    import json
    import shutil
    import tempfile

    from auto_maintainer.labs.sessions import LabSessionServer
    from auto_maintainer.store.sqlite import SqliteStore

    store = await SqliteStore.open(tmp_path / "am.db")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.configure({"local": LabMachine(workdir=str(tmp_path / "work"))})
    labs.hosts["local"] = LocalLabHost("local")
    source = tmp_path / "src"
    source.mkdir()
    (source / "README").write_text("x")
    folder = Path(tempfile.mkdtemp(prefix="am-lab-", dir="/tmp"))
    server = LabSessionServer(folder / "lab.sock", labs)
    await server.start()
    try:
        opened = await labs.open_session(
            LabReproducePayload(lab="local", summary="s", sides=["head"]),
            "acme/widget",
            10,
            {"head": tar_base64(str(source), ["README"])},
            "act_disc0001",
            binding=LabBinding(),
        )
        sid = opened["session"]
        token = labs.session_token(sid)
        assert token
        pid_file = tmp_path / "disc.pid"
        body = json.dumps(
            {
                "command": (
                    f"setsid sleep 300 </dev/null >/dev/null 2>&1 & echo $! > {pid_file}; "
                    "echo ready; sleep 300"
                ),
                "side": "head",
            }
        ).encode()
        reader, writer = await asyncio.open_unix_connection(str(server.socket_path))
        req = (
            f"POST /run HTTP/1.1\r\nHost: localhost\r\n"
            f"x-lab-session: {token}\r\n"
            f"content-type: application/json\r\n"
            f"content-length: {len(body)}\r\n\r\n"
        ).encode() + body
        writer.write(req)
        await writer.drain()
        # Wait until the command prints "ready" and wrote its child's pid.
        buf = b""
        while b"ready" not in buf:
            chunk = await asyncio.wait_for(reader.read(4096), 10)
            assert chunk
            buf += chunk
        child_pid = int(pid_file.read_text().strip())
        assert _alive(child_pid)

        # Simulate the agent container dying / disconnecting.
        writer.close()
        await writer.wait_closed()
        for _ in range(80):
            if not _alive(child_pid) and labs._sessions[sid].active_commands == 0:
                break
            await asyncio.sleep(0.1)
        assert not _alive(child_pid), "disconnected command's process was stopped"
        assert labs._sessions[sid].active_commands == 0
        await labs.close_session(sid)
    finally:
        await server.stop()
        await store.close()
        shutil.rmtree(folder, ignore_errors=True)


async def test_terminal_job_and_transient_clean_failure_are_reclaimed(
    tmp_path: Path,
) -> None:
    """Sessions of ended jobs are closed by ``expire_sessions`` and not adopted by
    ``recover_sessions``; a failed remote cleanup is retried on the next tick."""
    from auto_maintainer.domain.records import Job, JobStatus
    from auto_maintainer.store.sqlite import SqliteStore

    clock = FixedClock()
    store = await SqliteStore.open(tmp_path / "am.db")
    host = FakeLabHost("gpu-01")
    labs = LabExecutor({}, {}, store, clock)
    labs.configure({"gpu-01": LabMachine(workdir="/data/am")})
    labs.hosts["gpu-01"] = host
    try:
        job = Job(
            id="job_done1",
            playbook="reproduce",
            key="reproduce:acme/widget#11",
            repo="acme/widget",
            number=11,
            pool="lab",
            status=JobStatus.RUNNING,
            created_at=clock.now(),
            updated_at=clock.now(),
        )
        await store.upsert_job(job)
        opened = await labs.open_session(
            LabReproducePayload(lab="gpu-01", summary="s", sides=["head"]),
            "acme/widget",
            11,
            {"head": ""},
            "act_term0001",
            binding=LabBinding(),
            job=job.id,
        )
        sid = opened["session"]
        # Mark the job cancelled while the session still looks active.
        labs._sessions[sid].active_commands = 1
        job.status = JobStatus.CANCELLED
        await store.save_job(job)
        # First close attempt fails transiently on the host.
        host.results = [CommandResult(exit_code=255, stderr="ssh dropped")]
        assert await labs.expire_sessions() == 1
        assert labs.session_token(sid) is None
        assert sid in labs._retry_clean
        # Next janitor pass retries and completes cleanup.
        host.results = [CommandResult(exit_code=0)]
        assert await labs.expire_sessions() == 0
        assert sid not in labs._retry_clean
        assert await store.get_state("lab-sessions:open") == {}

        # A session whose job already ended is cleaned up, not adopted, on restart.
        job2 = Job(
            id="job_fail2",
            playbook="reproduce",
            key="reproduce:acme/widget#12",
            repo="acme/widget",
            number=12,
            pool="lab",
            status=JobStatus.RUNNING,
            created_at=clock.now(),
            updated_at=clock.now(),
        )
        await store.upsert_job(job2)
        opened2 = await labs.open_session(
            LabReproducePayload(lab="gpu-01", summary="s", sides=["head"]),
            "acme/widget",
            12,
            {"head": ""},
            "act_term0002",
            binding=LabBinding(),
            job=job2.id,
        )
        job2.status = JobStatus.FAILED
        await store.save_job(job2)
        restarted = LabExecutor({}, {}, store, clock)
        restarted.configure({"gpu-01": LabMachine(workdir="/data/am")})
        restarted.hosts["gpu-01"] = host
        assert await restarted.recover_sessions() == 1
        assert restarted.session_token(opened2["session"]) is None
    finally:
        await store.close()


async def test_template_run_tags_and_stops_processes_on_exit(tmp_path: Path) -> None:
    """Template lab runs tag their commands with ``AM_LAB_RUN`` and stop their
    processes in ``finally`` before removing the worktree."""
    from auto_maintainer.domain.actions import LabRunPayload
    from auto_maintainer.domain.profile import LabTemplate, RepoProfile
    from auto_maintainer.store.sqlite import SqliteStore

    store = await SqliteStore.open(tmp_path / "am.db")
    host = FakeLabHost("gpu-01")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.hosts["gpu-01"] = host
    profile = RepoProfile(
        repo="acme/widget",
        labs={
            "gpu-01": LabBinding(
                use=True,
                base_clone="/data/repo",
                worktree_root="/data/wt",
                templates={"smoke": LabTemplate(run="bash run.sh", needs_gpu=False)},
            )
        },
    )
    try:
        host.results = [
            CommandResult(exit_code=0),
            CommandResult(exit_code=124, timed_out=True),
            CommandResult(exit_code=0),
        ]
        res = await labs.run(
            profile,
            LabRunPayload(lab="gpu-01", template="smoke"),
            "acme/widget",
            15,
            "a" * 40,
            "act_tpl1",
        )
        assert res["timed_out"] is True
        run_env = host.commands[1][2]
        assert run_env["AM_LAB_RUN"].startswith("labrun_")
        cleanup = host.commands[2][0]
        assert f"AM_LAB_RUN={run_env['AM_LAB_RUN']}" in cleanup
        assert "kill -TERM" in cleanup
        assert "worktree remove --force /data/wt/pr-15" in cleanup
    finally:
        await store.close()


async def test_stopping_queued_job_and_exhausting_retries_close_session(
    tmp_path: Path,
) -> None:
    """Cancelling a queued job closes its kept lab session via the engine hook, and
    ``keeps_session`` stops keeping a session once a job uses its final attempt."""
    from auto_maintainer.domain.agents import AgentResult
    from auto_maintainer.domain.events import Event, EventKind
    from auto_maintainer.domain.records import Job, JobStatus
    from auto_maintainer.playbooks.base import keeps_session
    from auto_maintainer.testing.harness import Harness

    h = await Harness.create(tmp_path)
    try:
        job = Job(
            id="job_retry1",
            playbook="reproduce",
            key="reproduce:acme/widget#18",
            repo="acme/widget",
            number=18,
            pool="lab",
            status=JobStatus.QUEUED,
            attempts=1,
            max_attempts=3,
            created_at=h.clock.now(),
            updated_at=h.clock.now(),
        )
        await h.store.upsert_job(job)
        opened = await h.service.a.lab_runner.open_session(
            LabReproducePayload(lab="gpu-01", summary="s", sides=["head"]),
            "acme/widget",
            18,
            {"head": ""},
            "act_q001",
            job=job.id,
        )
        sid = opened["session"]
        ctx = await h.service.context_for(job, Event(kind=EventKind.SCHEDULE_TICK))
        timed_out = AgentResult(
            runtime="fake", ok=False, error="timed out", error_kind="timeout"
        )
        assert keeps_session(ctx, timed_out) is True
        job.attempts = job.max_attempts
        assert keeps_session(ctx, timed_out) is False

        stopped = await h.service.engine.stop_job(job.id, "maria")
        assert stopped is not None and stopped.status == JobStatus.CANCELLED
        assert sid in h.service.a.lab_runner.closed
    finally:
        await h.close()


async def test_active_session_at_restart_survives_idle_deadline_up_to_hard_ceiling(
    tmp_path: Path,
) -> None:
    """When a restart interrupts an active lab command after the idle deadline has
    passed (but before ``hard_deadline``), ``recover_sessions`` adopts the session
    and slides its deadline instead of removing its run folder; once past
    ``hard_deadline`` it is cleaned up."""
    from auto_maintainer.store.sqlite import SqliteStore

    clock = FixedClock()
    store = await SqliteStore.open(tmp_path / "am.db")
    started = asyncio.Event()
    gate = asyncio.Event()

    class _BlockingHost(FakeLabHost):
        async def run(
            self,
            command: str,
            *,
            cwd: str | None = None,
            env=None,
            timeout: float = 1800,
            stdin: str | None = None,
            on_output=None,
        ) -> CommandResult:
            if "long_train" in command:
                started.set()
                await gate.wait()
            return await super().run(
                command,
                cwd=cwd,
                env=env,
                timeout=timeout,
                stdin=stdin,
                on_output=on_output,
            )

    host = _BlockingHost("gpu-01")
    labs = LabExecutor({}, {}, store, clock)
    labs.configure({"gpu-01": LabMachine(workdir="/data/am", timeout_seconds=600)})
    labs.hosts["gpu-01"] = host
    try:
        opened = await labs.open_session(
            LabReproducePayload(
                lab="gpu-01",
                summary="long run",
                sides=["base", "head"],
                timeout_seconds=600,
                hard_timeout_seconds=3600,
            ),
            "acme/widget",
            19,
            {"base": "", "head": ""},
            "act_actv0001",
            binding=LabBinding(),
        )
        sid = opened["session"]
        tok = labs.session_token(sid)
        assert tok

        cmd_task = asyncio.create_task(labs.run_in_session(tok, "long_train"))
        await asyncio.wait_for(started.wait(), 5)
        # Advance past the 600s idle limit while the quiet command is still running
        # (well below the 3600s hard deadline), then simulate an abrupt restart.
        clock.advance(seconds=1200)

        restarted = LabExecutor({}, {}, store, clock)
        restarted.configure(
            {"gpu-01": LabMachine(workdir="/data/am", timeout_seconds=600)}
        )
        restarted.hosts["gpu-01"] = host
        assert await restarted.recover_sessions() == 0
        new_tok = restarted.session_token(sid)
        assert new_tok and new_tok != tok
        info = restarted.session_info(new_tok)
        assert info is not None and info["seconds_left"] == 600
        res = await restarted.run_in_session(new_tok, "echo base-ok", side="base")
        assert res["exit_code"] == 0

        # Once past the hard ceiling, restart cleans it up.
        clock.advance(seconds=3000)
        expired = LabExecutor({}, {}, store, clock)
        expired.configure(
            {"gpu-01": LabMachine(workdir="/data/am", timeout_seconds=600)}
        )
        expired.hosts["gpu-01"] = host
        assert await expired.recover_sessions() == 1
        assert expired.session_token(sid) is None

        gate.set()
        await cmd_task
    finally:
        await store.close()


async def test_service_start_recovers_lab_sessions_after_loading_machines(
    tmp_path: Path,
) -> None:
    """``Service.start`` configures machines from settings before calling
    ``lab_runner.recover_sessions`` so recovery sees configured hosts."""
    from auto_maintainer.testing.harness import Harness

    h = await Harness.create(tmp_path)
    events: list[str] = []
    orig_configure = h.service.a.lab_runner.configure

    def spy_configure(machines):
        events.append("configure")
        orig_configure(machines)

    async def spy_recover() -> int:
        events.append("recover")
        return 0

    h.service.a.lab_runner.configure = spy_configure  # type: ignore[method-assign]
    h.service.a.lab_runner.recover_sessions = spy_recover  # type: ignore[attr-defined]
    try:
        await h.service.start()
        assert "configure" in events and "recover" in events
        assert events.index("configure") < events.index("recover")
    finally:
        await h.service.stop()
        await h.close()
