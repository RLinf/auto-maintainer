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

"""Self-improvement (design 5.12): a reviewer's request becomes a PR on the service's code.

A request comes from chat (``dashboard.command`` with ``command: improve``). An agent
changes a worktree of the service's own repository at its default branch, following
that repository's ``AGENTS.md``, and adds tests. The playbook runs the test suite,
the linter, the format check, and the dashboard build itself; what fails goes back
to the agent, at most ``MAX_REPAIRS`` times. Only a change that passes them all
becomes a ``code.pr``
action; the actuator pushes it to an ``am/self/...`` branch and opens the PR. Nothing
reaches the service's default branch or its running code until a maintainer of its
repository approves the merge and, separately, the deploy.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, ClassVar

from pydantic import BaseModel, Field

from ..domain.actions import ActionKind, CodePrPayload, make_action
from ..domain.agents import AgentTask, TaskKind
from ..domain.events import Event, EventKind
from ..domain.ports import CommandResult
from ..domain.profile import RepoProfile
from ..domain.records import ChatMessage
from ..domain.settings import (
    UV_OFFLINE_SYNC,
    effective_pypi_mirror,
    pypi_env,
    uv_mirror_install,
    uv_mirror_prep,
)
from .answers import clip
from .base import Playbook, PlaybookContext, PlaybookResult, may_succeed_later
from .prompts import schema_hint, untrusted

TESTS = [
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
LINT = ["uv", "run", "--frozen", "ruff", "check", "."]
FORMAT = ["uv", "run", "--frozen", "ruff", "format", "--check", "."]
DASHBOARD = [
    "sh",
    "-c",
    "cd ui && npm ci --no-audit --no-fund && npm run build",
]
CHECKS = (
    ("tests", TESTS, 1800),
    ("lint", LINT, 300),
    ("format", FORMAT, 300),
    ("dashboard", DASHBOARD, 900),
)
"""What a change must pass before it becomes a PR: name, command, timeout. The code
repository's CI (``.github/workflows/ci.yml``) runs the same."""

MAX_REPAIRS = 5
"""Turns the agent gets, after its first, to fix what the checks found."""

MAX_STALLED_REPAIRS = 2
"""Consecutive edited repair turns that leave the same check failures before stopping."""

FAILURE_OUTPUT = 6_000
"""Characters of a failed check's output, from its end, that the agent reads."""


class ImproveSummary(BaseModel):
    """How the change reads on its PR, written from the diff after the work is done."""

    title: str = Field(
        description=(
            "PR title: `<type>(<scope>): <description>`, imperative; the description at most "
            "50 characters, lowercase start, no final period."
        )
    )
    summary: str = Field(
        description="What changed and why, for the PR description: the behavior, the files, the design sections touched."
    )
    notes: str = Field(
        default="",
        description="Anything a maintainer should check before approving: risks, follow-ups, open questions.",
    )


MAX_DIFF_FOR_SUMMARY = 60_000
"""Characters of the diff the summarizing agent reads."""


class SelfImprove(Playbook):
    """Runs only when the owner of this service approved the request
    (the chat's request card). The agent edits a worktree and does not need to answer
    in a fixed format: the diff says what it did, and a short second task describes
    the diff for the PR."""

    name = "self_improve"
    triggers: ClassVar = (EventKind.DASHBOARD_COMMAND,)
    pool = "agent"
    needs_profile = False

    def accepts(self, event: Event, profile: RepoProfile | None) -> bool:
        return event.payload.get("command") == "improve" and bool(
            str(event.payload.get("request") or "").strip()
        )

    def key(self, event: Event) -> str:
        return f"self_improve:{event.payload.get('request_id') or event.id}"

    async def run(self, ctx: PlaybookContext, event: Event) -> PlaybookResult:
        code_repo = ctx.service.code_repo
        thread_id = event.payload.get("thread_id")
        if not code_repo:
            await _tell(
                ctx,
                thread_id,
                "This service has no code repository configured (`code_repo` in local.yaml), so it cannot change its own code.",
            )
            return PlaybookResult(failed="no code repository is configured")
        request = str(event.payload["request"]).strip()
        by = event.payload.get("by")
        approved_by = event.payload.get("approved_by")
        # The request a maintainer of the code repository approved, the asker's own
        # messages, and the service's own code: nothing from outside the team, so a
        # bypass the agent's settings allow applies.
        ctx.trusted_input = True
        base = await ctx.forge.default_branch_sha(code_repo)
        path = await ctx.workspace.prepare(
            code_repo, None, base, ctx.service.code_branch
        )
        mirror = effective_pypi_mirror(ctx.service.pypi_mirror)
        task_env = pypi_env(mirror) if mirror else {}
        try:
            if mirror:
                # Pre-populate ``.venv`` from the mirror before the agent runs tests so
                # ``uv run --frozen`` does not fetch from ``files.pythonhosted.org``.
                await sync_with_mirror(ctx, path, mirror)
            work = await ctx.ask(
                AgentTask(
                    kind=TaskKind.SELF_IMPROVE,
                    prompt=_prompt(request, by, event.payload.get("context") or ""),
                    workdir=path,
                    mode="workspace_write",
                    repo=code_repo,
                    env=task_env,
                )
            )
            if not work.ok:
                if may_succeed_later(work):
                    await _tell(
                        ctx,
                        thread_id,
                        f"I could not work on the change yet ({work.error}); I will try again.",
                    )
                    raise RuntimeError(f"self-improvement agent failed: {work.error}")
                await _tell(
                    ctx, thread_id, f"I could not work on the change: {work.error}"
                )
                return PlaybookResult(failed=work.error or "the agent failed")
            account = work.text.strip()
            changes = await ctx.workspace.changes(path)
            if not changes.patch.strip():
                await _tell(
                    ctx,
                    thread_id,
                    "I did not change any code."
                    + (f" {clip(account, 1500)}" if account else ""),
                )
                return PlaybookResult(result={"done": False})
            checks = await run_checks(ctx, path, mirror=mirror)
            repairs = 0
            stalled = 0
            nudged_unchanged = False
            same_failure = False
            prev_failures = check_failures(checks)
            prev_patch = changes.patch
            while failed_checks(checks) and repairs < MAX_REPAIRS:
                repairs += 1
                fixed = await ctx.ask(
                    AgentTask(
                        kind=TaskKind.SELF_IMPROVE,
                        prompt=_repair_prompt(
                            request,
                            checks,
                            unchanged_worktree=nudged_unchanged,
                            same_failure=same_failure,
                        ),
                        workdir=path,
                        mode="workspace_write",
                        repo=code_repo,
                        env=task_env,
                    ),
                    after=work,
                )
                if not fixed.ok:
                    break
                work = fixed
                account = fixed.text.strip() or account
                after = await ctx.workspace.changes(path)
                if after.patch == prev_patch:
                    if nudged_unchanged:
                        break
                    nudged_unchanged = True
                    same_failure = False
                    continue
                nudged_unchanged = False
                prev_patch = after.patch
                checks = await run_checks(ctx, path, mirror=mirror)
                if not failed_checks(checks):
                    break
                current_failures = check_failures(checks)
                if prev_failures and current_failures == prev_failures:
                    stalled += 1
                    same_failure = True
                    if stalled >= MAX_STALLED_REPAIRS:
                        break
                else:
                    stalled = 0
                    same_failure = False
                prev_failures = current_failures
            if failed_checks(checks):
                changes = await ctx.workspace.changes(path)
                failing = ", ".join(failed_checks(checks))
                tries = f"{repairs + 1} {'tries' if repairs else 'try'}"
                await _tell(
                    ctx,
                    thread_id,
                    f"I did not open a PR: after {tries}, these checks still fail: "
                    f"{failing}. Files I changed: "
                    f"{', '.join(changes.files[:40]) or 'none'}.\n\n"
                    + "\n".join(
                        format_check(name, " ".join(argv), result)
                        for name, argv, result in checks
                        if result.exit_code != 0
                    ),
                )
                return PlaybookResult(
                    failed=f"checks still fail after {tries}: {failing}",
                    result={"files": changes.files, "failed": failed_checks(checks)},
                )
            changes = await ctx.workspace.changes(path)
            if not changes.patch.strip():
                await _tell(
                    ctx,
                    thread_id,
                    "I did not change any code."
                    + (f" {clip(account, 1500)}" if account else ""),
                )
                return PlaybookResult(result={"done": False})
            described = await ctx.ask(
                AgentTask(
                    kind=TaskKind.SELF_IMPROVE,
                    prompt=_summary_prompt(request, changes.patch, account),
                    workdir=path,
                    mode="read_only",
                    repo=code_repo,
                ),
                ImproveSummary,
            )
        finally:
            await ctx.workspace.release(path)

        if described.ok and described.structured is not None:
            summary = ImproveSummary.model_validate(described.structured)
        else:  # the PR still says what was asked and shows the diff
            summary = ImproveSummary(
                title=request.splitlines()[0],
                summary=clip(account, 8000) or "See the diff.",
            )
        title = _title(summary.title)
        branch = f"am/self/{_slug(title)}-{event.id[-6:]}"
        body = "\n\n".join(
            part
            for part in [
                (f"Requested by {by} in chat" if by else "Requested in chat")
                + (f", approved to start by {approved_by}" if approved_by else "")
                + ":",
                "> " + request.replace("\n", "\n> "),
                "## What changed\n" + summary.summary,
                "## Checks\n"
                + "\n".join(
                    format_check(name, " ".join(argv), result)
                    for name, argv, result in checks
                ),
                "## The agent's account\n" + clip(account, 8000) if account else "",
                "## Notes for the reviewer\n" + summary.notes if summary.notes else "",
                f"Files: {', '.join(changes.files[:40])}",
                f"Drafted by auto-maintainer with {work.runtime}. A maintainer of this "
                "repository must approve the merge, and then the deploy, before the service "
                "runs this code.",
            ]
            if part
        )
        action = make_action(
            ActionKind.CODE_PR,
            code_repo,
            CodePrPayload(
                branch=branch,
                title=title,
                body=body,
                patch=changes.patch,
                base_sha=changes.base_sha,
                requested_by=by,
                approved_by=approved_by,
                thread_id=thread_id,
            ),
            discriminator=branch,
        )
        action.provenance.requested_by = by
        action.rationale = f"self-improvement requested by {by or 'a reviewer'}"
        return PlaybookResult(
            actions=[action],
            result={"branch": branch, "files": changes.files, "repairs": repairs},
        )


CLOSING = (
    "Do not commit, push, or open a PR: the service does that, and a maintainer approves "
    "it. Wait for every command you start to finish and read its result; do not end "
    "while one still runs. When you are done, end with a short message: what you "
    "changed, and the commands you ran with their results."
)


def _prompt(request: str, by: Any, context: str) -> str:
    parts = [
        "You are changing auto-maintainer's own code: this worktree is its repository. "
        "Read AGENTS.md first and follow it. docs/design.md is long: find the sections "
        "for the modules you touch (search its headings) and read those, not the whole "
        "file.",
        f"A reviewer{f' ({by})' if by else ''} asked for this in a conversation with the service:\n\n{request}",
    ]
    if context:
        parts.append(f"What they wrote earlier in that conversation:\n\n{context}")
    parts.append(
        "Implement what was asked, and no more, with the smallest change that fits the "
        "existing design, with tests, and update AGENTS.md and docs/design.md where the "
        "behavior they describe changes. Run `uv run --frozen ruff format .`, `uv run "
        "--frozen ruff check .`, and the tests of what you changed (`uv run --frozen "
        "pytest -q tests/<file>`), and fix "
        "what fails. After you finish, the service runs the whole suite, Ruff, the "
        "format check, and the dashboard build, and sends you anything that fails. If the request cannot or "
        "should not be done, change nothing and say why. If doing it well needs more "
        "than one PR's worth of change (a module redesigned, or more than about 15 "
        "files), change nothing either: say so, and propose how to split it into "
        "requests that each make one PR. " + CLOSING
    )
    return "\n\n".join(parts)


def failure_blocks(
    checks: list[tuple[str, list[str], CommandResult]],
) -> list[str]:
    """Prompt blocks for each failing check, showing the tail of its output."""
    return [
        f"`{' '.join(argv)}` exited with {result.exit_code}"
        + (" (timed out)" if result.timed_out else "")
        + ":\n"
        + untrusted(
            f"checks.{name}",
            (result.stdout + result.stderr).strip()[-FAILURE_OUTPUT:],
            FAILURE_OUTPUT,
        )
        for name, argv, result in checks
        if result.exit_code != 0
    ]


def _repair_prompt(
    request: str,
    checks: list[tuple[str, list[str], CommandResult]],
    *,
    unchanged_worktree: bool = False,
    same_failure: bool = False,
) -> str:
    """The next turn of the editing agent, or a fresh agent in the same worktree:
    what was asked, and the end of each failing check's output."""
    intro = (
        "The service ran its checks on your change to auto-maintainer's own code, "
        "and some failed. The worktree still holds the change, and the service will "
        "not publish the change until every check passes. Diagnose the root cause of "
        "every failing check and fix it in the worktree — do not leave a failure "
        "unfixed or dismiss it as unrelated, pre-existing, or flaky. If a check fails "
        "due to a pre-existing bug, a flaky or timing-sensitive test, or an "
        "interaction with the check environment (such as parallel execution under "
        "`pytest -n auto`), fix that failure with the smallest clean change and note "
        "the separate fix in your closing message. Only leave the worktree unchanged "
        "if an external environment error (such as a missing tool or unreachable "
        "network) makes any code fix impossible, and state that exact blocker."
    )
    follow_up: list[str] = []
    if unchanged_worktree:
        follow_up.append(
            "Your previous repair turn made no changes to the worktree, so the checks "
            "were not re-run and are still failing. Do not give up or skip the "
            "failure — inspect the failing test or check, fix the underlying bug or "
            "flake in the worktree, and verify the fix before ending."
        )
    elif same_failure:
        follow_up.append(
            "Your previous edit left the same check failure(s). Re-examine the "
            "failure output and root cause, and try a different fix."
        )
    return "\n\n".join(
        [
            intro,
            *follow_up,
            f"What was asked:\n\n{request}",
            *failure_blocks(checks),
            "Re-run what failed (using the same flags, such as `pytest -n auto` or "
            "repeated runs for timing-sensitive tests, Ruff, the format check, or the "
            "dashboard build) and confirm it passes before you end. " + CLOSING,
        ]
    )


async def sync_with_mirror(
    ctx: PlaybookContext, path: Any, mirror: str
) -> tuple[list[str], CommandResult] | None:
    """Populate ``path/.venv`` from ``uv.lock`` through ``mirror`` without touching
    ``uv.lock``: ``uv run --frozen`` ignores ``UV_DEFAULT_INDEX`` and fetches from
    the ``files.pythonhosted.org`` URLs recorded in ``uv.lock``."""
    offline = await ctx.sandbox.run(
        list(UV_OFFLINE_SYNC), cwd=path, timeout=300, untrusted=True
    )
    if offline.exit_code == 0:
        return None
    for argv in uv_mirror_prep():
        result = await ctx.sandbox.run(argv, cwd=path, timeout=300, untrusted=True)
        if result.exit_code != 0:
            return argv, result
    for offline_argv, online_argv in uv_mirror_install(mirror):
        result = await ctx.sandbox.run(
            offline_argv, cwd=path, timeout=600, untrusted=True
        )
        if result.exit_code != 0:
            result = await ctx.sandbox.run(
                online_argv, cwd=path, timeout=600, untrusted=True
            )
            if result.exit_code != 0:
                return online_argv, result
    return None


async def _step(ctx: PlaybookContext, text: str) -> None:
    if ctx.report_step is not None:
        await ctx.report_step(text)


async def run_checks(
    ctx: PlaybookContext, path: Any, *, mirror: str | None = None
) -> list[tuple[str, list[str], CommandResult]]:
    """Run the code repository's checks (tests, lint, format, dashboard build) in ``path``.

    When ``system.self_improve_lab`` names a configured shared test machine, the
    checks run there (CPU-only, archive-only, zero credentials) with live step
    progress; any checks the machine cannot run (for instance ``dashboard`` without
    ``npm``), or all checks when the machine is unavailable, fall back to the local
    sandbox.
    """
    lab = ctx.service.self_improve_lab
    remote: list[tuple[str, list[str], CommandResult]] | None = None
    if lab and ctx.run_lab_checks is not None:
        await _step(ctx, f"Running checks on test machine {lab} (CPU only)…")
        remote = await ctx.run_lab_checks(
            lab,
            path,
            CHECKS,
            mirror=mirror,
            on_step=lambda msg: _step(ctx, msg),
        )
        if remote is not None:
            done = {name for name, _, _ in remote}
            if "sync" in done:
                return remote
            remaining = [c for c in CHECKS if c[0] not in done]
            if not remaining:
                return remote
            names = ", ".join(n for n, _, _ in remaining)
            await _step(ctx, f"Running remaining checks in local sandbox: {names}…")
        else:
            await _step(
                ctx,
                f"Test machine {lab} unavailable for checks; falling back to local sandbox.",
            )

    done = {name for name, _, _ in remote} if remote is not None else set()
    to_run = [c for c in CHECKS if c[0] not in done]
    needs_python = any(argv[0] == "uv" for _, argv, _ in to_run)
    if mirror and needs_python:
        await _step(ctx, "Syncing Python environment in local sandbox…")
        failed = await sync_with_mirror(ctx, path, mirror)
        if failed is not None:
            argv, result = failed
            return [*(remote or []), ("sync", argv, result)]
    results: list[tuple[str, list[str], CommandResult]] = list(remote or [])
    for name, argv, timeout in to_run:
        await _step(ctx, f"Running {name} in local sandbox (`{' '.join(argv)}`)…")
        res = await ctx.sandbox.run(argv, cwd=path, timeout=timeout, untrusted=True)
        status = "passed" if res.exit_code == 0 else f"failed (exit {res.exit_code})"
        await _step(ctx, f"{name}: {status} ({res.duration_seconds:.1f}s)")
        results.append((name, argv, res))
    return results


_DIGITS = re.compile(r"\d+(\.\d+)?")
_TS_ERROR = re.compile(r"\berror\s+TS\d+:")
_FAILURE_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".css")
_FAILURE_PREFIXES = (
    "error",
    "ERROR",
    "npm ERR!",
    "npm error",
    "[vite:",
    "RollupError",
    "SyntaxError",
    "Build failed",
    "✗ ",
    "x Build failed",
)


def _is_failure_line(line: str) -> bool:
    """Whether ``line`` names a pytest, Ruff, TypeScript, Vite, or npm failure."""
    s = line.strip()
    return bool(s) and (
        line.startswith(("FAILED", "ERROR", "E ", "error", "Would reformat"))
        or s.startswith(_FAILURE_PREFIXES)
        or bool(_TS_ERROR.search(s))
        or (": " in s and s.split(":", 1)[0].split("(", 1)[0].endswith(_FAILURE_EXTS))
    )


def check_failures(checks: list[tuple[str, list[str], CommandResult]]) -> set[str]:
    """What the failing checks report, without their timings: the same set after a
    repair turn means the turn fixed nothing."""
    found: set[str] = set()
    for name, _, result in checks:
        if result.exit_code == 0:
            continue
        lines = (result.stdout + result.stderr).splitlines()
        matched = {
            f"{name}: {_DIGITS.sub('#', line.strip())}"
            for line in lines
            if _is_failure_line(line)
        }
        if matched:
            found.update(matched)
            continue
        non_empty = [line.strip() for line in lines if line.strip()]
        if non_empty:
            found.add(f"{name}: {_DIGITS.sub('#', non_empty[-1])}")
        else:
            suffix = " (timed out)" if result.timed_out else ""
            found.add(f"{name}: exit {result.exit_code}{suffix}")
    return found


def failed_checks(checks: list[tuple[str, list[str], CommandResult]]) -> list[str]:
    """Names of the checks that exited non-zero."""
    return [name for name, _, result in checks if result.exit_code != 0]


def _summary_prompt(request: str, patch: str, account: str) -> str:
    diff = (
        patch
        if len(patch) <= MAX_DIFF_FOR_SUMMARY
        else patch[:MAX_DIFF_FOR_SUMMARY] + "\n…"
    )
    return "\n\n".join(
        [
            "Describe this change to auto-maintainer's own code for its pull request. Read "
            "the diff; do not change any file.",
            f"What a reviewer asked for:\n\n{request}",
            *(
                [f"What the agent that made it said:\n\n{clip(account, 4000)}"]
                if account
                else []
            ),
            f"The diff:\n\n```diff\n{diff}\n```",
            schema_hint(ImproveSummary.model_json_schema()),
        ]
    )


def _title(title: str) -> str:
    """A PR title in the code repository's form: ``<type>(<scope>): <description>``, the
    description at most 50 ASCII characters, starting lowercase, without a final period."""
    ascii_text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    title = " ".join(ascii_text.split())
    m = re.match(r"^([a-z]+(?:\([^)]+\))?!?): (.*)$", title)
    prefix, description = (m.group(1), m.group(2)) if m else ("feat", title)
    description = description.rstrip(".").strip()[:50].rstrip(" .")
    description = (description[:1].lower() + description[1:]) or "change"
    return f"{prefix}: {description}"


def _slug(title: str) -> str:
    text = re.sub(r"^[a-z]+(\([^)]+\))?!?: ", "", title.lower())
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:40] or "change"


def format_check(name: str, command: str, result: CommandResult) -> str:
    """Format one check result as a Markdown list item for a PR or proposal body."""
    code = result.exit_code
    mark = "passed" if code == 0 else f"failed (exit {code})"
    tail = (result.stdout + result.stderr).strip()[-1500:]
    return f"- {name}: `{command}` {mark}" + (
        f"\n\n<details><summary>output</summary>\n\n```\n{tail}\n```\n</details>"
        if tail
        else ""
    )


async def _tell(ctx: PlaybookContext, thread_id: Any, text: str) -> None:
    if thread_id:
        await ctx.store.add_message(
            ChatMessage(thread_id=str(thread_id), role="assistant", text=text)
        )
