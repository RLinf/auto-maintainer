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

"""An agent's ``lab`` command, through the session socket, to a test machine."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

from auto_maintainer.agents.exec import LAB_CLI
from auto_maintainer.domain.actions import LabReproducePayload
from auto_maintainer.domain.clock import FixedClock
from auto_maintainer.domain.ports import CommandResult
from auto_maintainer.domain.profile import LabBinding
from auto_maintainer.domain.settings import LabMachine
from auto_maintainer.labs.executor import LabExecutor
from auto_maintainer.labs.sessions import LabSessionServer
from auto_maintainer.testing.fakes import FakeLabHost


@pytest.fixture
async def door(tmp_path: Path):
    from auto_maintainer.store.sqlite import SqliteStore

    host = FakeLabHost("gpu-01")
    host.results = [
        CommandResult(exit_code=0, stdout="/home/ci"),
        CommandResult(exit_code=0),
    ]
    store = await SqliteStore.open(tmp_path / "am.db")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.configure({"gpu-01": LabMachine(forbid=[r"\bdocker\b"])})
    labs.hosts["gpu-01"] = host
    # A Unix socket path must be short.
    folder = Path(tempfile.mkdtemp(prefix="am-lab-", dir="/tmp"))
    server = LabSessionServer(folder / "lab.sock", labs)
    await server.start()
    opened = await labs.open_session(
        LabReproducePayload(lab="gpu-01", summary="s", sides=["head"]),
        "acme/widget",
        42,
        {"head": ""},
        "act_12345678",
        binding=LabBinding(),
    )
    token = labs.session_token(opened["session"])
    yield host, server, token
    await server.stop()
    shutil.rmtree(folder, ignore_errors=True)


async def _lab(
    server: LabSessionServer, token: str, *args: str
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(LAB_CLI),
        *args,
        env={"AM_LAB_SESSION": token, "AM_LAB_SOCKET": str(server.socket_path)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return proc.returncode or 0, out.decode(), err.decode()


async def test_lab_runs_a_command_on_the_machine_and_streams_its_output(door) -> None:
    host, server, token = door
    host.results = [CommandResult(exit_code=3, stdout="step 1\nstep 2")]
    code, out, _ = await _lab(server, token, "--", "make check")
    assert (code, out) == (3, "step 1\nstep 2\n")
    assert host.commands[-1][0].endswith("make check")
    assert host.commands[-1][1] == "/home/ci/am-labs/acme__widget-42-12345678/head"
    code, out, _ = await _lab(server, token, "--info")
    assert code == 0 and json.loads(out)["sides"] == ["head"]


async def test_lab_refuses_what_the_machine_forbids_and_unknown_tokens(door) -> None:
    host, server, token = door
    before = len(host.commands)
    code, _, err = await _lab(server, token, "--", "docker run x")
    assert code == 126 and "refused" in err
    code, _, err = await _lab(server, "not-a-token", "--", "ls")
    assert code == 1 and "no open session" in err
    code, _, err = await _lab(server, token, "--side", "base", "--", "ls")
    assert code == 1 and "no 'base' side" in err
    assert len(host.commands) == before, "nothing ran on the machine"


async def test_what_a_login_shell_prints_before_the_command_is_dropped() -> None:
    from auto_maintainer.labs.hosts import START, LocalLabHost, _AfterStart, after_start

    lines: list[str] = []

    async def seen(text: str) -> None:
        lines.append(text)

    kept = _AfterStart(seen)
    for text in [
        "=== welcome to the cluster ===",
        "PATH  /opt/bin",
        START,
        "ok",
        "done",
    ]:
        await kept.line(text)
    await kept.flush()
    assert lines == ["ok", "done"]
    assert after_start(f"banner\n{START}\nok\n") == "ok\n"
    assert after_start("no marker\n") == "no marker\n", "nothing is lost without it"

    lines.clear()
    result = await LocalLabHost("here").run("echo one; exit 3", on_output=seen)
    assert (result.exit_code, result.stdout, lines) == (3, "one\n", ["one"])


async def test_lab_exposes_all_idle_gpus_without_leasing(
    tmp_path: Path,
) -> None:
    """Sessions see every currently idle GPU without SQLite leasing, excluding busy
    GPUs; ``lab --gpus`` refreshes idle GPUs or clears them with ``0``."""
    from auto_maintainer.domain.ports import GpuStatus
    from auto_maintainer.store.sqlite import SqliteStore

    host = FakeLabHost(
        "gpu-01",
        gpus=[
            GpuStatus(index=0, memory_used_mib=0),
            GpuStatus(index=1, memory_used_mib=24000, processes=1),
            GpuStatus(index=2, memory_used_mib=0),
            GpuStatus(index=3, memory_used_mib=0),
        ],
    )
    store = await SqliteStore.open(tmp_path / "am.db")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.configure({"gpu-01": LabMachine()})
    labs.hosts["gpu-01"] = host
    folder = Path(tempfile.mkdtemp(prefix="am-lab-", dir="/tmp"))
    server = LabSessionServer(folder / "lab.sock", labs)
    await server.start()
    try:
        payload = LabReproducePayload(
            lab="gpu-01", summary="s", sides=["head"], wants_gpu=True
        )
        mine = await labs.open_session(
            payload,
            "acme/widget",
            42,
            {"head": ""},
            "act_mine0001",
            binding=LabBinding(),
        )
        other = await labs.open_session(
            payload,
            "acme/widget",
            43,
            {"head": ""},
            "act_other001",
            binding=LabBinding(),
        )
        assert mine["gpus"] == [0, 2, 3]
        assert other["gpus"] == [0, 2, 3], "no leasing: both sessions see all idle GPUs"
        token = labs.session_token(mine["session"])
        assert token
        await _lab(server, token, "--", "nvidia-smi")
        assert host.commands[-1][2]["CUDA_VISIBLE_DEVICES"] == "0,2,3"
        code, out, _ = await _lab(server, token, "--gpus", "0")
        assert code == 0 and "holds 0 GPU(s)" in out
        await _lab(server, token, "--", "echo cpu")
        assert host.commands[-1][2]["CUDA_VISIBLE_DEVICES"] == ""
        code, _, err = await _lab(server, token, "--gpus", "4")
        assert code == 1 and "not idle" in err
        code, out, _ = await _lab(server, token, "--gpus", "3")
        assert code == 0 and "holds 3 GPU(s): 0, 2, 3" in out
    finally:
        await server.stop()
        await store.close()
        shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.parametrize(
    ("command", "refused"),
    [
        ('grep -n "ray.shutdown\\|Shutting down" run.log | tail -5', []),
        ("grep -r 'pkill' docs/", []),
        ("python -c 'print(\"reboot\")'", []),
        ("rm -rf ./build /tmp/run", []),
        ("pytest tests && ray stop", ["stops every Ray job on the machine"]),
        ("sudo apt install x", ["uses sudo"]),
        ("echo $(sudo id)", ["uses sudo"]),
        ("if busy; then reboot; fi", ["shuts the machine down"]),
        ("pkill -f train.py", ["kills processes it did not start"]),
        ("rm -rf /", ["removes a root or home directory"]),
        ("systemctl restart docker", ["changes services or scheduled jobs"]),
    ],
)
def test_the_machine_refuses_a_command_only_where_it_runs(
    command: str, refused: list[str]
) -> None:
    """A word inside a search pattern or a string is no command: only one that runs
    is refused (two harmless reviews' commands were before)."""
    from auto_maintainer.domain.labs import script_refusals

    assert script_refusals(command) == refused


async def test_lab_asks_the_service_for_the_reviews_reproduction(door) -> None:
    """`lab --reproduce` hands its brief and who holds the session to the service's
    hook, and says what the service answered; without the hook it starts nothing."""
    host, server, token = door
    before = len(host.commands)
    code, _, err = await _lab(server, token, "--reproduce", "--", "follow the docs")
    assert code == 1 and "starts no reproductions" in err
    asked: list[tuple[dict, str]] = []

    async def start(owner: dict, brief: str) -> dict:
        asked.append((owner, brief))
        return {"started": True, "note": "it starts on gpu-01"}

    server.on_reproduce = start
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(LAB_CLI),
        "--reproduce",
        env={"AM_LAB_SESSION": token, "AM_LAB_SOCKET": str(server.socket_path)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate(b"Run the quickstart on one GPU.\n")
    assert proc.returncode == 0 and out.decode().strip() == "it starts on gpu-01"
    [(owner, brief)] = asked
    assert (owner["repo"], owner["number"], owner["lab"]) == (
        "acme/widget",
        42,
        "gpu-01",
    )
    assert brief == "Run the quickstart on one GPU.\n"
    code, _, err = await _lab(server, "not-a-token", "--reproduce", "--", "x")
    assert code == 1 and "no open session" in err
    assert len(asked) == 1 and len(host.commands) == before, (
        "nothing ran on the machine"
    )


async def test_lab_timeout_automatically_resets_connection_and_stops_processes(
    door,
) -> None:
    """When a remote command times out, the executor resets the host transport and
    stops leftover processes tagged with the session id so subsequent commands work."""
    host, server, token = door
    host.results = [
        CommandResult(exit_code=-9, timed_out=True),
        CommandResult(exit_code=0, stdout="stopped 2\n"),
        CommandResult(exit_code=0, stdout="PING\n"),
    ]
    code, _, err = await _lab(server, token, "--timeout", "1", "--", "sleep 999")
    assert code == -9 or code != 0
    assert "timed out" in err
    assert host.resets == 1
    assert (
        "kill -TERM" in host.commands[-1][0]
        and "AM_LAB_RUN=lab_" in host.commands[-1][0]
    )

    code, out, _ = await _lab(server, token, "--timeout", "1", "--", "echo PING")
    assert (code, out) == (0, "PING\n")


async def test_lab_client_disconnect_cancels_hung_command_and_releases_session(
    tmp_path: Path,
) -> None:
    """If the ``lab`` client is killed while a command hangs, the server cancels the
    in-flight command, resets the host, stops remote processes, and unlocks the
    session so the next ``lab`` command succeeds instead of hanging on the lock."""
    from auto_maintainer.store.sqlite import SqliteStore

    started = asyncio.Event()
    cancelled = asyncio.Event()

    class _HangingHost(FakeLabHost):
        async def run(
            self,
            command: str,
            *,
            cwd: str | None = None,
            env=None,
            timeout: float = 600,
            stdin: str | None = None,
            on_output=None,
        ) -> CommandResult:
            if "hang_forever" in command:
                started.set()
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            return await super().run(
                command,
                cwd=cwd,
                env=env,
                timeout=timeout,
                stdin=stdin,
                on_output=on_output,
            )

    host = _HangingHost("gpu-01")
    host.results = [
        CommandResult(exit_code=0, stdout="/home/ci"),
        CommandResult(exit_code=0),
    ]
    store = await SqliteStore.open(tmp_path / "am.db")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.configure({"gpu-01": LabMachine()})
    labs.hosts["gpu-01"] = host
    folder = Path(tempfile.mkdtemp(prefix="am-lab-", dir="/tmp"))
    server = LabSessionServer(folder / "lab.sock", labs)
    await server.start()
    try:
        opened = await labs.open_session(
            LabReproducePayload(lab="gpu-01", summary="s", sides=["head"]),
            "acme/widget",
            42,
            {"head": ""},
            "act_disc0001",
            binding=LabBinding(),
        )
        token = labs.session_token(opened["session"])
        assert token
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(LAB_CLI),
            "--",
            "hang_forever",
            env={"AM_LAB_SESSION": token, "AM_LAB_SOCKET": str(server.socket_path)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(started.wait(), 5)
        host.results = [
            CommandResult(exit_code=0, stdout="stopped 1\n"),
            CommandResult(exit_code=0, stdout="PING\n"),
        ]
        proc.kill()
        await proc.wait()
        await asyncio.wait_for(cancelled.wait(), 5)

        code, out, err = await asyncio.wait_for(
            _lab(server, token, "--timeout", "1", "--", "echo PING"), 5
        )
        assert (code, out) == (0, "PING\n"), err
        assert host.resets >= 1
        assert any("AM_LAB_RUN=lab_" in cmd for cmd, _, _ in host.commands)
    finally:
        await server.stop()
        await store.close()
        shutil.rmtree(folder, ignore_errors=True)


async def test_lab_reset_cancels_stuck_command_stops_processes_and_reconnects(
    tmp_path: Path,
) -> None:
    """``lab --reset`` breaks out of a stuck in-flight command, resets the host
    connection, stops leftover session processes, verifies the session directory,
    and restores ``lab --`` and ``lab --sync``."""
    from auto_maintainer.store.sqlite import SqliteStore

    started = asyncio.Event()

    class _StuckHost(FakeLabHost):
        async def run(
            self,
            command: str,
            *,
            cwd: str | None = None,
            env=None,
            timeout: float = 600,
            stdin: str | None = None,
            on_output=None,
        ) -> CommandResult:
            if "stuck_cmd" in command:
                started.set()
                await asyncio.sleep(3600)
            return await super().run(
                command,
                cwd=cwd,
                env=env,
                timeout=timeout,
                stdin=stdin,
                on_output=on_output,
            )

    host = _StuckHost("gpu-01")
    host.results = [
        CommandResult(exit_code=0, stdout="/home/ci"),
        CommandResult(exit_code=0),
    ]
    store = await SqliteStore.open(tmp_path / "am.db")
    labs = LabExecutor({}, {}, store, FixedClock())
    labs.configure({"gpu-01": LabMachine()})
    labs.hosts["gpu-01"] = host
    folder = Path(tempfile.mkdtemp(prefix="am-lab-", dir="/tmp"))
    server = LabSessionServer(folder / "lab.sock", labs)
    await server.start()
    try:
        opened = await labs.open_session(
            LabReproducePayload(lab="gpu-01", summary="s", sides=["head"]),
            "acme/widget",
            42,
            {"head": ""},
            "act_rst00001",
            binding=LabBinding(),
        )
        token = labs.session_token(opened["session"])
        assert token
        stuck = asyncio.create_task(labs.run_in_session(token, "stuck_cmd"))
        await asyncio.wait_for(started.wait(), 5)

        host.results = [
            CommandResult(exit_code=0, stdout="stopped 3\n"),
            CommandResult(exit_code=0, stdout="ok"),
            CommandResult(exit_code=0, stdout="PING\n"),
        ]
        code, out, err = await _lab(server, token, "--reset")
        assert code == 0, err
        assert "reset session on gpu-01" in out
        assert "cancelled 1 command(s)" in out
        assert "stopped 3 process(es)" in out
        assert host.resets == 1
        assert stuck.cancelled()

        code, out, err = await _lab(server, token, "--timeout", "1", "--", "echo PING")
        assert (code, out) == (0, "PING\n"), err

        # Invalid token and unreachable probe report clear errors.
        code, _, err = await _lab(server, "bad-token", "--reset")
        assert code == 1 and "no open session" in err
        host.results = [
            CommandResult(exit_code=0, stdout="stopped 0\n"),
            CommandResult(exit_code=255, stderr="Connection timed out", timed_out=True),
        ]
        code, _, err = await _lab(server, token, "--reset")
        assert code == 1 and "could not reconnect" in err
    finally:
        await server.stop()
        await store.close()
        shutil.rmtree(folder, ignore_errors=True)


async def test_ssh_lab_host_rotates_control_path_and_retries_stale_master(
    monkeypatch, tmp_path: Path
) -> None:
    """``SshLabHost.reset()`` stops accepting on the old ControlMaster and rotates
    ``ControlPath``; when a cached ControlMaster dies with exit 255 before the
    remote shell starts, ``run()`` resets and retries once transparently."""
    from auto_maintainer.labs import hosts
    from auto_maintainer.subproc import ProcResult

    calls: list[list[str]] = []
    outcomes = [
        # 1. Initial healthy command establishes _connected=True.
        ProcResult(0, f"{hosts.START}\nhello\n", "", 0.1),
        # 2. Cached ControlMaster fails before START marker.
        ProcResult(255, "", "mux_client_request_session: read from master failed", 0.1),
        # 3. reset() sends -O stop to old ControlPath.
        ProcResult(0, "", "", 0.05),
        # 4. Retry on fresh ControlPath succeeds.
        ProcResult(0, f"{hosts.START}\nrecovered\n", "", 0.1),
    ]

    async def fake_run(argv, **kwargs):
        calls.append(list(argv))
        res = outcomes.pop(0)
        on_line = kwargs.get("on_line")
        if on_line is not None:
            for line in res.stdout.splitlines():
                await on_line(line)
        return res

    monkeypatch.setattr(hosts, "run", fake_run)
    host = hosts.SshLabHost("gpu-01", "10.0.0.5", control_dir=tmp_path)
    first = await host.run("echo hello", timeout=10)
    assert (first.exit_code, first.stdout) == (0, "hello\n")

    second = await host.run("echo recovered", timeout=10)
    assert (second.exit_code, second.stdout) == (0, "recovered\n")
    assert len(calls) == 4
    # Call 3 was ssh -O stop on the original ControlPath.
    assert "-O" in calls[2] and "stop" in calls[2]
    old_ctrl = [a for a in calls[0] if a.startswith("ControlPath=")][0]
    stop_ctrl = [a for a in calls[2] if a.startswith("ControlPath=")][0]
    new_ctrl = [a for a in calls[3] if a.startswith("ControlPath=")][0]
    assert stop_ctrl == old_ctrl
    assert new_ctrl != old_ctrl and "am-1-" in new_ctrl
