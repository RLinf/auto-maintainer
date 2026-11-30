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

"""The service updates its own checkout, only to commits on its default branch.

A deploy checks the target commit out in a staging worktree, syncs its environment,
and runs its tests there, unless the caller says the commit is checked already (its
CI passed) or is to go untested (``SystemSettings.deploy_checks``). Only when they
pass does the service's own checkout move to the commit (a fast-forward of the branch, or a detached checkout), after which the
environment is synced again and the dashboard rebuilt when Node is available. The
previous commit is written to ``deploy.json`` so that ``am supervise`` can roll back
if the new version fails to start. The caller then restarts the service: ``am serve``
exits with ``RESTART_EXIT_CODE`` and the supervisor (or systemd) starts it again.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from ..domain.ports import CommitInfo, DeployResult, UpdateStatus
from ..domain.settings import (
    UV_OFFLINE_SYNC,
    effective_pypi_mirror,
    pypi_env,
    uv_mirror_install,
    uv_mirror_prep,
)
from ..subproc import ProcResult, run

STATUS_FETCH_SECONDS = 60.0
"""How long ``status`` reuses its last fetch of the branch: the Service page reads the
status whenever it loads or hears that an action ran, and a fetch from GitHub takes
seconds. A deploy always fetches."""

STATUS_STALE_SECONDS = 1800.0
"""Up to this old, ``status`` answers from its last fetch at once and fetches again
behind it, so the Service page waits on GitHub only before the first fetch or after
a long pause."""

RESTART_EXIT_CODE = 75
"""``am serve`` exits with this code to ask its supervisor for a restart."""

DEFAULT_SYNC = ["uv", "sync", "--frozen"]
DEFAULT_TEST = [
    "uv",
    "run",
    "--frozen",
    "pytest",
    "-q",
    "-n",
    "auto",
    "-x",
    "-m",
    "not live_agent and not live",
]


Source = Callable[[], Awaitable[tuple[str, str, str | None]]]
"""Where the service's repository is fetched from: ``(url, git user, token)``."""

_HELPER = "!f() { echo username=$AM_GIT_USER; echo password=$AM_GIT_TOKEN; }; f"
TRACKING = "refs/remotes/am-code"
"""Where fetched commits of the service's repository are kept in the checkout."""


class GitServiceUpdater:
    """Implements ``ServiceUpdater`` over the git checkout the service runs from.

    Updates come from the service's repository itself (``source``), whatever remotes
    the checkout was cloned with, so a host cloned from one repository runs what is
    merged in the fork its owner named.

    Args:
        checkout: The service's own git checkout.
        state_dir: Where staging worktrees and ``deploy.json`` go.
        branch: The default branch of the service's repository.
        source: Its URL and the service's credentials there; ``None`` fetches the
            checkout's ``origin``.
        repo: Its name, for messages.
        test_command: Run in the staging worktree; a non-zero exit stops the deploy.
    """

    def __init__(
        self,
        checkout: Path,
        state_dir: Path,
        *,
        branch: str = "main",
        source: Source | None = None,
        repo: str = "origin",
        test_command: list[str] | None = None,
        sync_command: list[str] | None = None,
        pypi_mirror: str | None = None,
    ) -> None:
        self.checkout = checkout
        self.state_dir = state_dir
        self.branch = branch
        self.source = source
        self.repo = repo
        self.test_command = test_command or DEFAULT_TEST
        self.sync_command = sync_command or list(DEFAULT_SYNC)
        self.pypi_mirror = pypi_mirror
        self._fetched_at: float | None = None
        self._fetching: asyncio.Future[None] | None = None

    def _uv_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.pypi_mirror:
            env.update(pypi_env(self.pypi_mirror))
            env.pop("UV_INDEX_URL", None)
        return env

    async def _sync(self, cwd: Path, log: list[str], *, tail: int = 4000) -> ProcResult:
        """Sync ``cwd/.venv``; when a PyPI mirror is configured and the default
        ``uv sync --frozen`` is in use, export the locked hashes and install through
        the mirror without touching ``uv.lock``."""
        env = self._uv_env()
        mirror = (
            effective_pypi_mirror(self.pypi_mirror, os.environ)
            if self.sync_command == DEFAULT_SYNC
            else None
        )
        if mirror is None:
            result = await run(self.sync_command, cwd=cwd, env=env, timeout=1800)
            log.append(
                f"$ {' '.join(self.sync_command)}\n{(result.stdout + result.stderr)[-tail:]}"
            )
            return result
        offline = await run(list(UV_OFFLINE_SYNC), cwd=cwd, env=env, timeout=300)
        if offline.ok:
            log.append(
                f"$ {' '.join(UV_OFFLINE_SYNC)}\n{(offline.stdout + offline.stderr)[-tail:]}"
            )
            return offline
        for argv in uv_mirror_prep():
            result = await run(argv, cwd=cwd, env=env, timeout=300)
            if not result.ok:
                log.append(
                    f"$ {' '.join(argv)}\n{(result.stdout + result.stderr)[-tail:]}"
                )
                return result
        last = offline
        for offline_argv, online_argv in uv_mirror_install(mirror):
            result = await run(offline_argv, cwd=cwd, env=env, timeout=1800)
            used = offline_argv
            if not result.ok:
                result = await run(online_argv, cwd=cwd, env=env, timeout=1800)
                used = online_argv
            log.append(f"$ {' '.join(used)}\n{(result.stdout + result.stderr)[-tail:]}")
            last = result
            if not result.ok:
                return result
        return last

    @property
    def upstream(self) -> str:
        return f"{TRACKING}/{self.branch}"

    async def _recent_fetch(self, *, refresh: bool = False) -> None:
        """``upstream`` as fetched within ``STATUS_FETCH_SECONDS``; callers that ask
        at once share one fetch. A fetch up to ``STATUS_STALE_SECONDS`` old is used
        at once while the branch is fetched again in the background, unless
        ``refresh`` is set (then the caller waits for a fresh fetch)."""
        age = (
            time.monotonic() - self._fetched_at
            if self._fetched_at is not None
            else None
        )
        if not refresh and age is not None and age < STATUS_FETCH_SECONDS:
            return
        if self._fetching is None or self._fetching.done():
            self._fetching = asyncio.ensure_future(self._fetch())
            # Read: a fetch nobody waits for may fail; the next status tries again.
            self._fetching.add_done_callback(lambda f: f.cancelled() or f.exception())
        if not refresh and age is not None and age < STATUS_STALE_SECONDS:
            return
        await asyncio.shield(self._fetching)

    async def _fetch(self) -> None:
        """The branch of the service's repository, into ``upstream``; the token goes
        to git through a credential helper, never on the command line."""
        url, user, token = (
            await self.source() if self.source else ("origin", "x-access-token", None)
        )
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "AM_GIT_USER": user,
            "AM_GIT_TOKEN": token or "",
        }
        result = await run(
            [
                "git",
                "-c",
                "credential.helper=",
                "-c",
                f"credential.helper={_HELPER}",
                "fetch",
                "-q",
                url,
                f"+refs/heads/{self.branch}:{self.upstream}",
            ],
            cwd=self.checkout,
            env=env,
            timeout=120,
        )
        if not result.ok:
            raise RuntimeError(
                f"fetching {self.branch} of {self.repo} failed: "
                f"{result.stderr.strip()[-500:]}"
            )
        self._fetched_at = time.monotonic()

    @property
    def state_file(self) -> Path:
        return self.state_dir / "deploy.json"

    async def _git(
        self, *args: str, cwd: Path | None = None, timeout: float = 300
    ) -> str:
        result = await run(["git", *args], cwd=cwd or self.checkout, timeout=timeout)
        if not result.ok:
            raise RuntimeError(
                f"git {' '.join(args)} failed: {result.stderr.strip()[-500:]}"
            )
        return result.stdout.strip()

    async def confirm(self) -> dict | None:
        """Mark the last deploy healthy; return its record the first time, else ``None``."""
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if state.get("reported"):
            return None
        state.update({"confirmed": True, "reported": True})
        self.state_file.write_text(json.dumps(state), encoding="utf-8")
        return state

    async def status(self, *, refresh: bool = False) -> UpdateStatus:
        try:
            running = await self._git("rev-parse", "HEAD")
            branch = await self._git("rev-parse", "--abbrev-ref", "HEAD")
            dirty = bool(
                await self._git("status", "--porcelain", "--untracked-files=no")
            )
        except RuntimeError as e:
            return UpdateStatus(running_sha="", error=str(e))
        try:
            await self._recent_fetch(refresh=refresh)
            upstream = await self._git("rev-parse", self.upstream)
            log = await self._git(
                "log", "--format=%H%x09%an%x09%s", f"HEAD..{self.upstream}"
            )
        except RuntimeError as e:
            return UpdateStatus(
                running_sha=running, branch=branch, dirty=dirty, error=str(e)
            )
        pending = []
        for line in log.splitlines():
            sha, _, rest = line.partition("\t")
            author, _, subject = rest.partition("\t")
            pending.append(CommitInfo(sha=sha, author=author, subject=subject))
        return UpdateStatus(
            running_sha=running,
            branch=branch,
            upstream_sha=upstream,
            pending=pending,
            dirty=dirty,
        )

    async def deploy(self, sha: str, *, test: bool = True) -> DeployResult:
        log: list[str] = []
        previous = await self._git("rev-parse", "HEAD")
        if await self._git("status", "--porcelain", "--untracked-files=no"):
            return DeployResult(
                ok=False,
                sha=sha,
                previous_sha=previous,
                log="the checkout has local changes",
            )
        await self._fetch()
        target = await self._git("rev-parse", f"{sha}^{{commit}}")
        ancestor = await run(
            [
                "git",
                "merge-base",
                "--is-ancestor",
                target,
                self.upstream,
            ],
            cwd=self.checkout,
        )
        if not ancestor.ok:
            return DeployResult(
                ok=False,
                sha=target,
                previous_sha=previous,
                log=f"{target[:12]} is not on {self.branch} of {self.repo}",
            )
        if test:
            failed = await self._test(target, previous, log)
            if failed is not None:
                return failed
        else:
            log.append(f"{target[:12]} not tested here")
        return await self._switch(target, previous, log)

    async def _test(
        self, target: str, previous: str, log: list[str]
    ) -> DeployResult | None:
        """Run the tests of ``target`` in a staging worktree; the failed result, or
        ``None`` when they pass."""
        staging = self.state_dir / "releases" / target[:12]
        shutil.rmtree(staging, ignore_errors=True)
        staging.parent.mkdir(parents=True, exist_ok=True)
        await self._git("worktree", "add", "-q", "--detach", str(staging), target)
        try:
            sync = await self._sync(staging, log)
            if not sync.ok:
                return DeployResult(
                    ok=False, sha=target, previous_sha=previous, log="\n".join(log)
                )
            result = await run(
                self.test_command, cwd=staging, env=self._uv_env(), timeout=1800
            )
            log.append(
                f"$ {' '.join(self.test_command)}\n{(result.stdout + result.stderr)[-4000:]}"
            )
            if not result.ok:
                return DeployResult(
                    ok=False, sha=target, previous_sha=previous, log="\n".join(log)
                )
        finally:
            await run(
                ["git", "worktree", "remove", "--force", str(staging)],
                cwd=self.checkout,
            )
            shutil.rmtree(staging, ignore_errors=True)
        return None

    async def _switch(self, target: str, previous: str, log: list[str]) -> DeployResult:
        """Move the checkout to ``target``, sync it, build the dashboard, and record
        the previous commit for ``am supervise`` to roll back to."""
        branch = await self._git("rev-parse", "--abbrev-ref", "HEAD")
        if branch == self.branch:
            await self._git("merge", "--ff-only", "-q", target)
        else:
            await self._git("checkout", "-q", "--detach", target)
        await self._sync(self.checkout, log, tail=2000)
        if (self.checkout / "ui" / "package.json").is_file() and shutil.which("npm"):
            for argv in (
                ["npm", "ci", "--no-audit", "--no-fund"],
                ["npm", "run", "build"],
            ):
                built = await run(argv, cwd=self.checkout / "ui", timeout=900)
                log.append(
                    f"$ {' '.join(argv)} (ui)\n{(built.stdout + built.stderr)[-1000:]}"
                )
                if not built.ok:
                    log.append("the dashboard build failed; the previous build stays")
                    break
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(
                {
                    "previous_sha": previous,
                    "sha": target,
                    "at": datetime.now(UTC).isoformat(),
                    "confirmed": False,
                }
            ),
            encoding="utf-8",
        )
        return DeployResult(
            ok=True, sha=target, previous_sha=previous, log="\n".join(log)
        )


async def export_source(checkout: Path, root: Path) -> Path | None:
    """The service's own code at the commit it runs, as files under ``root/<commit>``,
    for agents to read: what ``git archive`` gives, so no ``.git`` folder (whose
    settings may hold credentials), nothing untracked, and no build output. Made
    once per commit and left read-only; older exports are removed. ``None`` when
    ``checkout`` is not a git checkout."""
    if not (checkout / ".git").exists():
        return None
    head = await run(["git", "rev-parse", "HEAD"], cwd=checkout, timeout=30)
    if not head.ok:
        return None
    sha = head.stdout.strip()[:12]
    target = root / sha
    if target.is_dir():
        return target
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f".{sha}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    archive = root / f".{sha}.tar"
    made = await run(
        ["git", "archive", "--format=tar", "-o", str(archive), "HEAD"],
        cwd=checkout,
        timeout=300,
    )
    if not made.ok:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    unpacked = await run(["tar", "-xf", str(archive), "-C", str(tmp)], timeout=300)
    archive.unlink(missing_ok=True)
    if not unpacked.ok:
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    await run(["chmod", "-R", "a-w", str(tmp)], timeout=120)
    os.replace(tmp, target)
    for old in root.iterdir():
        if old.name != sha and not old.name.startswith("."):
            await run(["chmod", "-R", "u+w", str(old)], timeout=120)
            shutil.rmtree(old, ignore_errors=True)
    return target
