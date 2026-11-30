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

"""Lab hosts reached locally or over SSH (design 5.10)."""

from __future__ import annotations

import contextlib
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path

from ..domain.ports import CommandResult, GpuStatus
from ..subproc import run

GPU_QUERY = "nvidia-smi --query-gpu=index,uuid,memory.used,memory.total,utilization.gpu --format=csv,noheader,nounits"
APPS_QUERY = "nvidia-smi --query-compute-apps=gpu_uuid,pid --format=csv,noheader"


def parse_gpus(gpus_csv: str, apps_csv: str) -> list[GpuStatus]:
    per_uuid: dict[str, int] = {}
    for line in apps_csv.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if parts and parts[0]:
            per_uuid[parts[0]] = per_uuid.get(parts[0], 0) + 1
    out = []
    for line in gpus_csv.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5 or not parts[0].isdigit():
            continue
        out.append(
            GpuStatus(
                index=int(parts[0]),
                memory_used_mib=int(float(parts[2])),
                memory_total_mib=int(float(parts[3])),
                utilization_pct=int(float(parts[4]))
                if parts[4].replace(".", "").isdigit()
                else 0,
                processes=per_uuid.get(parts[1], 0),
            )
        )
    return out


START = "\x1eam: command starts"
"""What the login shell prints once its profile ran, just before the command: what a
machine's profile prints (a welcome banner, notices) comes before it and is dropped."""


def _script(command: str, cwd: str | None, env: dict[str, str] | None) -> str:
    exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in (env or {}).items())
    prefix = f"cd {shlex.quote(cwd)} && " if cwd else ""
    body = f"printf '\\036am: command starts\\n'; {command}"
    return f"{prefix}{'env ' + exports + ' ' if exports else ''}bash -lc {shlex.quote(body)}"


class _AfterStart:
    """Passes on the lines a command prints after ``START``, holding back what the
    login shell printed before it; when ``START`` never comes, nothing is dropped."""

    def __init__(self, on_output: Callable[[str], Awaitable[None]] | None) -> None:
        self._on_output = on_output
        self._held: list[str] = []
        self.started = False

    async def line(self, text: str) -> None:
        if self.started:
            if self._on_output is not None:
                await self._on_output(text)
        elif text == START:
            self.started = True
            self._held.clear()
        else:
            self._held.append(text)

    async def flush(self) -> None:
        if not self.started and self._on_output is not None:
            for text in self._held:
                await self._on_output(text)
        self._held.clear()


def after_start(stdout: str) -> str:
    """``stdout`` from ``START`` on, or all of it when the marker is missing."""
    head, sep, rest = stdout.partition(START + "\n")
    if sep:
        return rest
    return stdout[: -len(START)] if stdout.endswith(START) else stdout


class _Host:
    name: str

    async def _shell(
        self,
        script: str,
        timeout: float,
        stdin: str | None = None,
        on_output: Callable[[str], Awaitable[None]] | None = None,
    ) -> CommandResult:
        raise NotImplementedError

    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float = 600,
        stdin: str | None = None,
        on_output: Callable[[str], Awaitable[None]] | None = None,
    ) -> CommandResult:
        filtered = _AfterStart(on_output)
        result = await self._shell(
            _script(command, cwd, env), timeout, stdin, filtered.line
        )
        await filtered.flush()
        return result.model_copy(update={"stdout": after_start(result.stdout)})

    async def gpu_status(self) -> list[GpuStatus]:
        gpus = await self._shell(GPU_QUERY, 30)
        if gpus.exit_code != 0:
            return []
        apps = await self._shell(APPS_QUERY, 30)
        return parse_gpus(gpus.stdout, apps.stdout if apps.exit_code == 0 else "")

    async def reset(self) -> None:
        """Drop any cached transport state so the next command starts fresh."""


class LocalLabHost(_Host):
    def __init__(self, name: str) -> None:
        self.name = name

    def ssh_command(self) -> str | None:
        return None

    def mirror_url(self, path: str) -> str:
        return path

    async def _shell(
        self,
        script: str,
        timeout: float,
        stdin: str | None = None,
        on_output: Callable[[str], Awaitable[None]] | None = None,
    ) -> CommandResult:
        r = await run(
            ["bash", "-c", script], timeout=timeout, stdin=stdin, on_line=on_output
        )
        return CommandResult(
            exit_code=r.exit_code,
            stdout=r.stdout,
            stderr=r.stderr,
            duration_seconds=r.duration_seconds,
            timed_out=r.timed_out,
        )


class SshLabHost(_Host):
    """One shared SSH connection per host (ControlMaster), batch mode only. ``user``,
    ``port``, ``proxy_jump``, and ``identity_file`` are the machine's ``User``,
    ``Port``, ``ProxyJump``, and ``IdentityFile``, checked by ``machine_problems``;
    unset, the service user's SSH config decides. With ``config_file`` (a person's
    own machine), that config replaces the service user's, and its connections are
    kept in ``control_dir``, apart from the service's own."""

    def __init__(
        self,
        name: str,
        host: str,
        control_dir: Path | None = None,
        *,
        user: str | None = None,
        port: int | None = None,
        proxy_jump: str | None = None,
        identity_file: str | None = None,
        config_file: str | None = None,
    ) -> None:
        self.name = name
        self.host = host
        self._control_dir = control_dir or Path.home() / ".ssh"
        self._generation = 0
        self._control = str(self._control_dir / "am-%r@%h:%p")
        self._connected = False
        self._options: list[str] = ["-F", config_file] if config_file else []
        for option, value in (
            ("User", user),
            ("Port", port),
            ("ProxyJump", proxy_jump),
            ("IdentityFile", identity_file),
        ):
            if value:
                self._options += ["-o", f"{option}={value}"]
        if identity_file:
            self._options += ["-o", "IdentitiesOnly=yes"]

    def ssh_command(self) -> str:
        """``GIT_SSH_COMMAND`` using this host's validated SSH options and ControlMaster."""
        parts = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=30",
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={self._control}",
            "-o",
            "ControlPersist=10m",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            *self._options,
        ]
        return " ".join(shlex.quote(p) for p in parts)

    def mirror_url(self, path: str) -> str:
        """SSH URL of bare mirror ``path`` on this host for ``git push``."""
        return f"ssh://{self.host}/{path.lstrip('/')}"

    async def reset(self) -> None:
        """Stop accepting new channels on the current ControlMaster and rotate
        ``ControlPath`` so subsequent commands open a fresh SSH connection without
        killing other sessions already running on the old master."""
        old = self._control
        self._generation += 1
        self._control = str(self._control_dir / f"am-{self._generation}-%r@%h:%p")
        self._connected = False
        with contextlib.suppress(OSError):
            await run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    f"ControlPath={old}",
                    "-O",
                    "stop",
                    *self._options,
                    "--",
                    self.host,
                ],
                timeout=5,
            )

    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout: float = 600,
        stdin: str | None = None,
        on_output: Callable[[str], Awaitable[None]] | None = None,
    ) -> CommandResult:
        script = _script(command, cwd, env)
        was_connected = self._connected
        filtered = _AfterStart(on_output)
        result = await self._shell(script, timeout, stdin, filtered.line)
        if result.exit_code == 255 and not filtered.started and was_connected:
            # The cached ControlMaster failed before the remote shell even started;
            # rotate to a fresh connection and retry once.
            await self.reset()
            filtered = _AfterStart(on_output)
            result = await self._shell(script, timeout, stdin, filtered.line)
        await filtered.flush()
        if filtered.started or (result.exit_code == 0 and not result.timed_out):
            self._connected = True
        return result.model_copy(update={"stdout": after_start(result.stdout)})

    async def _shell(
        self,
        script: str,
        timeout: float,
        stdin: str | None = None,
        on_output: Callable[[str], Awaitable[None]] | None = None,
    ) -> CommandResult:
        argv = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=30",
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={self._control}",
            "-o",
            "ControlPersist=10m",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            *self._options,
            "--",
            self.host,
            script,
        ]
        r = await run(argv, timeout=timeout, stdin=stdin, on_line=on_output)
        return CommandResult(
            exit_code=r.exit_code,
            stdout=r.stdout,
            stderr=r.stderr,
            duration_seconds=r.duration_seconds,
            timed_out=r.timed_out,
        )
