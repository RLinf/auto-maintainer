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

"""Running a subprocess while handing its output to someone watching."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from auto_maintainer.subproc import run


async def test_each_line_is_heard_as_it_comes_and_the_output_is_kept() -> None:
    heard: list[str] = []

    async def hear(line: str) -> None:
        heard.append(line)

    script = "echo one; sleep 0.2; echo two >&2; cat; exit 3"
    result = await run(["bash", "-c", script], stdin="three\n", on_line=hear)
    assert result.exit_code == 3
    assert heard == ["one", "two", "three"]
    assert result.stdout == "one\nthree\n" and result.stderr == "two\n"


async def test_a_failing_listener_never_stops_the_run_and_timeouts_still_kill() -> None:
    async def broken(line: str) -> None:
        raise RuntimeError("the dashboard went away")

    ok = await run(["bash", "-c", "echo fine"], on_line=broken)
    assert ok.exit_code == 0 and ok.stdout == "fine\n"
    slow = await run(
        ["bash", "-c", "echo start; sleep 30"], timeout=0.5, on_line=broken
    )
    assert slow.timed_out and slow.stdout == "start\n"


def _alive_in_group(pid: int, pgid: int) -> bool:
    """Whether ``pid`` is still a live (non-zombie) process in process group ``pgid``."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    # /proc/<pid>/stat: "<pid> (<comm>) <state> <ppid> <pgrp> ..."; comm may contain ')'.
    after_comm = stat.rsplit(")", 1)[-1].split()
    if len(after_comm) < 3:
        return False
    state, pgrp = after_comm[0], int(after_comm[2])
    return pgrp == pgid and state not in {"Z", "X", "x"}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
async def test_cancelling_a_run_kills_its_process_group() -> None:
    started = asyncio.Event()
    pids: list[tuple[int, int]] = []

    async def hear(line: str) -> None:
        parts = line.split()
        if len(parts) == 2 and all(part.isdigit() for part in parts):
            pids.append((int(parts[0]), int(parts[1])))
            started.set()

    task = asyncio.create_task(
        run(["bash", "-c", "sleep 60 & echo $$ $!; wait"], timeout=30, on_line=hear)
    )
    await asyncio.wait_for(started.wait(), 5)
    assert pids
    pgid, child_pid = pids[0]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    deadline = time.monotonic() + 5.0
    while _alive_in_group(child_pid, pgid) and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    alive = _alive_in_group(child_pid, pgid)
    if alive:
        with contextlib.suppress(ProcessLookupError):
            os.kill(child_pid, signal.SIGKILL)
    assert not alive


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="checks /proc")
async def test_cancelling_run_kills_the_subprocess_group() -> None:
    started = asyncio.Event()
    pid_box: list[int] = []

    async def hear(line: str) -> None:
        if line.isdigit():
            pid_box.append(int(line))
            started.set()

    task = asyncio.create_task(
        run(["bash", "-c", "echo $$; sleep 60"], timeout=60, on_line=hear)
    )
    await asyncio.wait_for(started.wait(), 5)
    pid = pid_box[0]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The process group is killed and reaped before CancelledError propagates.
    assert not os.path.exists(f"/proc/{pid}")
