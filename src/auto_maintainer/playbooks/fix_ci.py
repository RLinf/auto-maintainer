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

"""A fix for a PR's failing CI, tested on a test machine or on ``code_repo`` (design 5.5).

A person asks for it on the PR page (``dashboard.command`` with ``command: fix_ci``),
optionally with a test machine. Their press approves the machine's session too: the
API submits it as a ``lab.reproduce`` drafted for them and approves it as they press,
and the actuator opens it. An agent reads the failed jobs, their logs, and the
service's diagnoses, and changes a checkout of the PR's head; with a session it copies
its checkout to the machine (``lab --sync``) and runs the failing steps there
(``lab -- ...``), every command checked against the machine's rules, until they pass
or it knows why not. It never commits, pushes, or posts. The playbook closes the
session and proposes the diff as a ``pr.fix`` drafted for that person, who pushes it as
themselves, as for a review's findings.

For an open self-improvement PR (``am/self/*``) on ``code_repo``, the service owner
asks from the Service or Home page (``service_pr: true``). An agent diagnoses and
fixes the failing CI jobs in a checkout of the PR's head, the playbook verifies the
fix with the service's own checks (``self_improve.run_checks``, with up to
``MAX_REPAIRS`` repair turns), and a passing fix is proposed as a ``code.update``
action for the owner to review and push onto the ``am/self/*`` branch.

The merge schedule asks too (``schedule: true``), on a scheduled PR's turn, for the
maintainer who scheduled it, when every failed job's root cause is a static check's
finding and the repository lets the schedule fix those (``merge.schedule.fix``). Then
the agent fixes only what those checks report, asks nobody, and runs no repository
code; a fix that changes only the files their causes name, in at most
``max_lines`` lines, is drafted as a ``pr.fix`` onto the PR's branch that the
pipeline approves as the scheduler (``actuator/pipeline.py:SCHEDULED``). Any other
fix is proposed to the scheduler as usual. How it went is kept under
``merge_schedule.fix_key`` for the merge job, which it wakes.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from ..domain import forges
from ..domain.actions import (
    ActionKind,
    ActionStatus,
    CodeUpdatePayload,
    FixPrPayload,
    Provenance,
    make_action,
)
from ..domain.agents import AgentTask, TaskKind
from ..domain.branch_ci import (
    BranchCiSnapshot,
    branch_ci_state_key,
    branch_failing_checks,
)
from ..domain.events import Event, EventKind
from ..domain.ids import same_commit, short_sha
from ..domain.merge_schedule import RESOLVE_ALL_MAX_LINES, fix_key
from ..domain.profile import RepoProfile
from ..domain.records import ActionRecord, CiObservation
from ..domain.run_ci import latest_checks
from ..domain.settings import effective_pypi_mirror, pypi_env
from ..domain.snapshot import FAILED_CONCLUSIONS, CheckRun, PrSnapshot, PrState
from .answers import checkout_paths, clip
from .base import (
    Playbook,
    PlaybookContext,
    PlaybookResult,
    Wait,
    keeps_session,
    may_succeed_later,
)
from .ci_doctor import OUTSIDE_LOGS, excerpt, failing_checks, outside_logs
from .fix import DESCRIBE, FixResult
from .prompts import (
    forge_note,
    pr_block,
    schema_hint,
    untrusted,
    work_lessons_block,
)
from .review_session import earlier_work
from .self_improve import (
    MAX_REPAIRS,
    _repair_prompt,
    _title,
    check_failures,
    failed_checks,
    format_check,
    run_checks,
    sync_with_mirror,
)


def _read_log(repo: str) -> str:
    """How the agent reads a failed job, on the forge ``repo`` is on."""
    if forges.info_of(repo).kind == "github":
        return (
            f"read its log (`gh run view RUN_ID --log-failed --repo {repo}`, or `gh api` "
            "for a job's log), the workflow that runs it under `.github/workflows/`"
        )
    return (
        "read the failure the service quotes for it below, and the CI configuration "
        "that runs it in the checkout (such as `.gitlab-ci.yml`)"
    )


FIX_CI = """You are fixing the failing CI of a pull request for {who}, inside an automated maintainer service. The working directory is a checkout of the PR's head commit.
- Find why each failed job below fails: {read_log}, and the service's diagnosis when there is one.
- Fix every failed job below, whatever causes it. Where the PR's change causes it, fix it in the PR's code with the smallest change that makes the job pass and keeps the PR author's approach. Where the cause lies outside the PR (a flaky test, the CI runner, a base branch that fails without this PR), still make the smallest change in this checkout that makes the job pass, and say in your summary that the cause is outside the PR, and where.
- Do not commit, push, or post, and never ask whether to: the service shows your changes to {who}, who decides whether to push them.
{test}
- When something blocks a sound fix (the intended behavior is unclear, two fixes are equally plausible), ask {who} with your tool for asking the user.
- Write any text in {public_language}: plain and specific.
- End with a short message: the cause of each failed job, what you changed for it, what you ran to check it and what came out, which causes lie outside the PR, and what you could not fix and why."""

ON_MACHINE = """- Test your fix on test machine {lab}, never here: `lab --sync` copies this checkout, as you changed it, to the machine, and `lab -- 'COMMAND'` (one quoted string) runs a command there in a fresh shell in that copy, after the machine's own setup; `lab --timeout MINUTES -- 'COMMAND'` gives a long step more time, `lab --info` says how long the session has left, and `lab --reset` cancels stuck commands, stops leftover session processes, and reconnects without losing your files or `$AM_LAB_KEEP`. Run the failing jobs' steps the way their workflow does (install what they install, then the failing tests or commands), and sync again after each change.
- Keep environments, downloaded checkpoints and datasets, and caches in `$AM_LAB_KEEP`, this PR's folder on the machine: later sessions of the PR get it too, while the copy of the code is fresh each session and removed with it. Look there first; an earlier session may have left what you need.
- Run each `lab` command in the foreground and wait until it exits, even when it takes many minutes: give your tool for running commands enough time, and if the tool moves it to the background anyway, wait on that task with the tool until it ends. Never end your turn while a command still runs or to continue later: the end of your turn ends the session and stops everything it started.
- When a step fails because of the machine (a missing package, a mirror, a path), fix it inside the copy and say what you changed; never use sudo or touch anything outside the session's folder and `$AM_LAB_KEEP`: the machine refuses commands that would."""

NO_MACHINE = """- Never run the repository's tests, builds, scripts, or the PR's code here: the repository's code runs only on its test machines, and none was chosen. Check what you changed by reading it and with the repository's static linters when it has them, and say which jobs and tests a run should cover."""

SCHEDULED_FIX_CI = """You are fixing the failing CI of a pull request for {who}, inside an automated merge schedule. The working directory is a checkout of the PR's head commit.
- Find why each failed job below fails: {read_log}, and the service's diagnosis when there is one.
- Do not commit, push, or post, and never ask whether to.
{test}
- Write any text in {public_language}: plain and specific.
- End with a short message: the cause of each failed job, what you changed for it (or why you left the checkout unchanged), what you ran to check it and what came out, and what you could not fix and why."""

SCHEDULED_FIX = """- This fix is for the merge schedule, which pushes it onto the PR's branch as {who} without showing it to anyone first, so the rules above narrow: fix only what the static checks below report (linters, formatters, type checkers), with the smallest edit to the lines they name, keeping what the code does. Change no other line and no other file, never ask anything, and never run the repository's code or tests. A fix that changes another file, or more than {max_lines} lines, is not pushed."""

SCHEDULED_FIX_ALL = """- This fix is for the merge schedule, which pushes it onto the PR's branch as {who} without showing it to anyone first.
- Fix ONLY failures demonstrably caused by this PR's own changes, with the smallest sound change that keeps the PR author's approach.
- NEVER modify unrelated subsystems or files outside this PR's scope to work around flaky tests, CI runner/infrastructure timeouts, or pre-existing base-branch failures.
- If a failure is flaky, runner/infrastructure-related, unrelated to this PR's diff, or lacks clear diagnostic evidence (such as a silent timeout with no traceback in code untouched by this PR), leave the checkout completely unchanged and explain why so the schedule hands it to a maintainer instead of polluting the PR.
- Keep the fix focused and minimal: fixes touching files outside the PR's scope or exceeding {max_lines} changed lines wait under Approvals instead of being pushed automatically. Never ask anything: nobody waits on this."""

SERVICE_FIX_CI = """You are fixing failing CI checks on a self-improvement pull request for auto-maintainer itself (`{repo}` #{number}, branch `{branch}`), for {who}. This worktree is a checkout of the PR's head commit.
- Read `AGENTS.md` first and follow it.
- Find why each failed job below fails: {read_log}, and read any log excerpts included below.
- Fix every failed job below with the smallest sound change that keeps the PR's intent and follows `AGENTS.md`.
- Run `uv run --frozen ruff format .`, `uv run --frozen ruff check .`, and the tests of what you changed (`uv run --frozen pytest -q tests/<file>`), and fix what fails. If a dashboard build check failed or you changed files under `ui/`, also run the dashboard build under `ui/` when its dependencies are present. After you finish, the service runs the full test suite, Ruff, the format check, and the dashboard build, and sends you anything that fails.
- Do not commit, push, or post, and never ask whether to: the service shows your diff to {who}, who decides whether to push it onto `{branch}`.
- When something blocks a sound fix (the intended behavior is unclear, two fixes are equally plausible), ask {who} with your tool for asking the user.
- Wait for every command you start to finish and read its result; do not end while one still runs.
- End with a short message: the cause of each failed job, what you changed for it, what you ran to check it and what came out, and what you could not fix and why."""

BRANCH_FIX_CI = """You are fixing failing CI on the default branch `{branch}` of `{repo}` (at commit `{sha}`) for {who}, inside an automated maintainer service. The working directory is a checkout of `{branch}` at `{sha}`.
- Find why each failed job below fails: {read_log}, inspect recent commits with `git log -n 10 --oneline` / `git show`, and read the service's diagnosis and log excerpts below.
- Fix every failed job below with the smallest sound change on `{branch}` that makes CI pass cleanly (either fixing the regression directly or minimally repairing the broken code/test).
- Do not commit, push, or post, and never ask whether to: the service will show your diff to {who}, who decides whether to open a fix PR from their personal fork into `{branch}`.
{test}
- When something blocks a sound fix (the intended behavior is unclear, two fixes are equally plausible), ask {who} with your tool for asking the user.
- Write any text in {public_language}: plain and specific.
- End with a short message: the cause of each failed job (and which recent commit/PR broke it if clear), what you changed for it, what you ran to check it and what came out, and what you could not fix and why."""

SESSION_GRACE_SECONDS = 600
"""How much longer than its session the agent's run may take, to finish its account."""


def _service_failed_checks(
    pr: PrSnapshot, chosen: set[str] | None = None
) -> list[CheckRun]:
    """The newest head-commit checks on ``code_repo`` that failed, filtered to
    ``chosen`` when provided."""
    return [
        c
        for c in latest_checks(pr.checks)
        if c.conclusion in FAILED_CONCLUSIONS and (not chosen or c.name in chosen)
    ]


async def _service_pr_logs(
    ctx: PlaybookContext, pr: PrSnapshot, checks: list[CheckRun]
) -> str:
    """Excerpts of the failed checks' logs on ``code_repo``, read by the service."""
    out: list[str] = []
    for c in checks:
        try:
            log = await ctx.ci.log_of(pr.repo, c)
        except Exception:
            log = None
        text = excerpt(log) if log else (c.summary or "").strip()
        if text:
            out.append(f"{c.name}:\n{text[-15_000:]}")
    return "\n\n".join(out)


def failed_jobs(
    pr: PrSnapshot, profile: RepoProfile, chosen: set[str] | None = None
) -> list[str]:
    """The failed jobs at the PR's head worth fixing (``ci_doctor.failing_checks``:
    the newest runs, without the repository's gate and summary jobs), those a person
    ``chosen`` when they chose, one line each, with the run to read."""
    return [
        f"- {c.workflow + ' / ' if c.workflow else ''}{c.name}: {c.conclusion}"
        + (f" (run {c.run_id})" if c.run_id else "")
        for c in failing_checks(pr, profile)
        if not chosen or c.name in chosen
    ]


def diagnoses(observations: list[CiObservation], names: set[str]) -> str:
    """What the service's CI diagnosis found for the failed jobs at this head."""
    lines = []
    for o in observations:
        if o.check_name not in names:
            continue
        line = f"- {o.check_name} ({o.category}): {o.explanation}"
        cause = o.root_cause
        if cause is not None:
            line += f"\n  Cause ({cause.origin}): {cause.failing}: {cause.cause}"
            if cause.fix:
                line += f"\n  Suggested fix: {cause.fix}"
            if cause.evidence:
                line += "\n  Log: " + " | ".join(cause.evidence[:5])
        lines.append(line)
    return "\n".join(lines)


_FAILING_PATH_RE = re.compile(r"([A-Za-z0-9_./-]+\.[A-Za-z0-9]+)(?:::[A-Za-z0-9_.-]+)?")


def static_files(observations: list[CiObservation], names: set[str]) -> set[str]:
    """The files that the static checks' findings among the failed jobs ``names``
    name (``RootCause.static``): all the schedule's own fix may change."""
    return {
        c.path
        for o in observations
        if o.check_name in names and o.root_cause is not None and o.root_cause.static
        for c in o.root_cause.culprits
    }


def _is_test_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return any(p.lower() in ("test", "tests") for p in parts[:-1])


def resolve_all_out_of_scope(
    changed_files: list[str],
    pr_paths: list[str],
    observations: list[CiObservation],
    names: set[str],
) -> list[str]:
    """Files edited by a ``resolve_all`` fix that lie outside the PR's own scope.

    Allowed for silent auto-push:
    - Any file already modified by the PR itself;
    - Any culprit file or failing test file named by an ``origin == 'change'`` root
      cause for the targeted jobs;
    - Any non-test sibling file in the same non-root directory as a non-test PR file
      or confirmed ``origin == 'change'`` culprit (so a small helper alongside edited
      code is allowed, while unrelated subsystems like ``pkg/scheduler/`` on a
      ``session_server`` PR are blocked and routed to human Approvals).
    """
    change_culprits: set[str] = set()
    failing_paths: set[str] = set()
    for o in observations:
        if o.check_name not in names or o.root_cause is None:
            continue
        if o.root_cause.origin != "change":
            continue
        for c in o.root_cause.culprits:
            if c.path:
                change_culprits.add(c.path.lstrip("./"))
        for match in _FAILING_PATH_RE.findall(o.root_cause.failing or ""):
            if "/" in match:
                failing_paths.add(match.lstrip("./"))

    exact = {p.lstrip("./") for p in pr_paths if p} | change_culprits | failing_paths
    allowed_dirs = {
        str(PurePosixPath(p).parent)
        for p in ({p.lstrip("./") for p in pr_paths if p} | change_culprits)
        if not _is_test_path(p) and str(PurePosixPath(p).parent) not in ("", ".")
    }
    beyond: list[str] = []
    for raw in changed_files:
        norm = raw.lstrip("./")
        if norm in exact:
            continue
        parent = str(PurePosixPath(norm).parent)
        if not _is_test_path(norm) and parent in allowed_dirs:
            continue
        beyond.append(raw)
    return sorted(beyond)


def has_confirmed_pr_cause(observations: list[CiObservation], names: set[str]) -> bool:
    """Whether every targeted job with an observation has a confirmed
    ``origin == 'change'`` root cause (and at least one such cause exists)."""
    by_job = {
        o.check_name: o.root_cause
        for o in observations
        if o.check_name in names and o.root_cause is not None
    }
    return bool(names) and all(
        (c := by_job.get(name)) is not None and c.origin == "change" for name in names
    )


def changed_lines(patch: str) -> int:
    """Added and removed lines in a ``git diff``."""
    return sum(
        1
        for line in patch.splitlines()
        if line[:1] in ("+", "-") and not line.startswith(("+++", "---"))
    )


def _request(ctx: PlaybookContext, event: Event) -> Event:
    """The request that started the job: its first event (later ones only wake it)."""
    return Event.model_validate(ctx.job.events[0]) if ctx.job.events else event


class FixCiPlaybook(Playbook):
    name = "fix_ci"
    triggers = (EventKind.DASHBOARD_COMMAND,)
    pool = "agent"
    needs_profile = False

    def accepts(self, event, profile) -> bool:  # type: ignore[no-untyped-def]
        cmd = event.payload.get("command")
        if not event.payload.get("by"):
            return False
        if cmd == "fix_branch_ci":
            return profile is not None and bool(event.repo)
        if cmd != "fix_ci" or event.number is None:
            return False
        return profile is not None or bool(event.payload.get("service_pr"))

    def key(self, event: Event) -> str:
        if event.payload.get("command") == "fix_branch_ci" or event.number is None:
            return f"fix_ci:{event.repo}:branch:req:{event.id}"
        return f"fix_ci:{event.repo}#{event.number}:req:{event.id}"

    async def run(self, ctx: PlaybookContext, event: Event) -> PlaybookResult:
        request = _request(ctx, event)
        if request.payload.get("command") == "fix_branch_ci":
            return await self._for_branch_ci(ctx, request)
        if request.payload.get("service_pr"):
            return await self._for_service_pr(ctx, request)
        profile = ctx.require_profile()
        assert request.repo and request.number
        by = str(request.payload["by"])
        ctx.requested_by = by
        ctx.agent = request.payload.get("agent") or None
        pr = await ctx.forge.get_pr(request.repo, request.number)
        if pr is None or pr.state != PrState.OPEN:
            return PlaybookResult(result={"skipped": "the PR is not open"})
        scheduled = bool(request.payload.get("schedule"))
        plan = profile.merge.schedule.fix
        resolve_all = profile.merge.schedule.resolve_all
        armed = 0
        if scheduled:
            arm = await ctx.store.get_arm(pr.repo, pr.number)
            tried = await ctx.store.get_state(fix_key(pr.repo, pr.number)) or {}
            if (
                arm is None
                or arm.armed_by.lower() != by.lower()
                or not same_commit(arm.sha, pr.head_sha)
                or not same_commit(tried.get("sha"), pr.head_sha)
                or tried.get("outcome") != "started"
            ):
                return PlaybookResult(
                    result={"skipped": f"{by} does not schedule it at this head"}
                )
            armed = int(arm.armed_at.timestamp())
            if not plan.enabled and not resolve_all:
                return await self._refused(
                    ctx, pr, "the repository does not let the schedule fix CI"
                )
        chosen = set(request.payload.get("jobs") or [])
        jobs = failed_jobs(pr, profile, chosen)
        outside = await outside_logs(ctx, pr, profile, chosen)
        if not jobs:
            if scheduled:
                return await self._refused(ctx, pr, "no CI job failed at its head")
            return PlaybookResult(result={"skipped": "no CI job failed at its head"})

        session_id: str | None = None
        machine_note = ""
        lab_action = "" if scheduled else str(request.payload.get("lab_action") or "")
        if lab_action:
            record = await ctx.store.get_action(lab_action)
            if record is not None and record.status in (
                ActionStatus.NEW,
                ActionStatus.PROPOSED,
                ActionStatus.QUEUED,
                ActionStatus.INTENT,
            ):
                return PlaybookResult(
                    wait=Wait(
                        kinds=[EventKind.ACTION_EXECUTED, EventKind.ACTION_FAILED],
                        seconds=6 * 3600,
                        reason="waiting for the test machine's session to open",
                        action_ids=[lab_action],
                    ),
                    result={"action": lab_action},
                )
            session_id, machine_note = self._session(record)

        ctx.trusted_input = await ctx.author_is_team(pr)
        names = {
            c.name
            for c in failing_checks(pr, profile)
            if not chosen or c.name in chosen
        }
        observations = await ctx.store.list_ci_observations(pr.repo, sha=pr.head_sha)
        if (
            scheduled
            and resolve_all
            and not has_confirmed_pr_cause(observations, names)
        ):
            return await self._refused(
                ctx,
                pr,
                "only CI failures with a confirmed PR root cause (origin=change) "
                "are auto-fixed by the schedule",
            )
        found = diagnoses(observations, names)
        auto_push_max_lines = (
            max(plan.max_lines, RESOLVE_ALL_MAX_LINES)
            if resolve_all
            else plan.max_lines
        )
        info = await ctx.forge.get_repo(pr.repo)
        workdir = await ctx.prepare_workdir(
            pr.repo, pr.number, pr.head_sha, info.default_branch
        )
        answer = described = None
        commands: list[dict[str, Any]] = []
        token = (
            ctx.lab_sessions.token(session_id)
            if session_id and ctx.lab_sessions is not None
            else None
        )
        try:
            if token and ctx.lab_sessions is not None and session_id:
                ctx.lab_sessions.allow_sync(session_id, workdir)
            lab = str(request.payload.get("lab") or "")
            note = str(request.payload.get("note") or "").strip()
            machine = ctx.service.machines.get(lab) if token else None
            lead_prompt = SCHEDULED_FIX_CI if scheduled else FIX_CI
            prompt = "\n\n".join(
                part
                for part in [
                    lead_prompt.format(
                        who=f"{by}, the maintainer who scheduled it to merge"
                        if scheduled
                        else f"{by}, a maintainer",
                        read_log=_read_log(pr.repo),
                        test=ON_MACHINE.format(lab=lab) if token else NO_MACHINE,
                        public_language=profile.languages.public,
                    ),
                    (
                        SCHEDULED_FIX_ALL.format(who=by, max_lines=auto_push_max_lines)
                        if resolve_all
                        else SCHEDULED_FIX.format(who=by, max_lines=plan.max_lines)
                    )
                    if scheduled
                    else "",
                    machine_note,
                    f"The environment and rules of {lab}, from its maintainers; follow "
                    f"them:\n{machine.description.strip()}"
                    if machine and machine.description.strip()
                    else "",
                    work_lessons_block(
                        await ctx.knowledge.agent_lessons(
                            pr.repo, [lab] if token and lab else []
                        )
                    ),
                    await earlier_work(ctx, pr) if token else "",
                    "Failed CI jobs at the PR's head "
                    f"{short_sha(pr.head_sha)}:\n" + "\n".join(jobs),
                    "The service's diagnosis of them:\n"
                    + untrusted("ci.diagnosis", found, 12_000)
                    if found
                    else "",
                    OUTSIDE_LOGS + untrusted("ci.outside_logs", outside, 40_000)
                    if outside
                    else "",
                    f"What {by} added: " + untrusted("maintainer.note", note, 2000)
                    if note
                    else "",
                    f"The PR is #{pr.number} in {pr.repo}; its base branch is at "
                    f"`origin/{info.default_branch}`.",
                    forge_note(pr),
                ]
                if part
            )
            seconds = 2400
            if token and ctx.lab_sessions is not None and session_id:
                seconds = (
                    max(seconds, ctx.lab_sessions.hard_seconds_left(session_id))
                    + SESSION_GRACE_SECONDS
                )
            answer = await ctx.ask(
                AgentTask(
                    kind=TaskKind.FIX,
                    prompt=prompt,
                    workdir=workdir,
                    mode="workspace_write",
                    skill_dirs=ctx.skill_dirs(),
                    repo=pr.repo,
                    pr=pr.number,
                    min_timeout_seconds=seconds,
                    lab_session=token,
                    env={"AM_LAB_SOCKET": str(ctx.service.lab_socket or "")}
                    if token
                    else {},
                )
            )
            account = checkout_paths(answer.text.strip(), workdir) if answer.ok else ""
            await ctx.keep_work_session(answer, workdir)
            changes = await ctx.workspace.changes(workdir)
            if answer.ok and changes.files:
                described = await ctx.ask(
                    AgentTask(
                        kind=TaskKind.FIX,
                        prompt="\n\n".join(
                            [
                                DESCRIBE.format(
                                    public_language=profile.languages.public
                                ),
                                "The agent was asked to fix these failed CI jobs; "
                                "use each job's name as its id:\n" + "\n".join(jobs),
                                *(
                                    [untrusted("agent.account", account, 12_000)]
                                    if account
                                    else []
                                ),
                                untrusted("fix.diff", changes.patch, 60_000),
                                schema_hint(FixResult.model_json_schema()),
                            ]
                        ),
                        workdir=workdir,
                        mode="read_only",
                        repo=pr.repo,
                        untrusted_input=True,
                    ),
                    FixResult,
                )
        finally:
            keep = keeps_session(ctx, answer)
            await ctx.release_workdir(workdir, keep=keep)
            if session_id and ctx.lab_sessions is not None:
                if keep:
                    await ctx.lab_sessions.stop_processes(session_id)
                else:
                    closed = await ctx.lab_sessions.close(session_id)
                    commands = list((closed or {}).get("commands") or [])
        if answer is None or not answer.ok:
            error = answer.error if answer else "no answer"
            if answer is not None and may_succeed_later(answer):
                raise RuntimeError(f"the CI fix agent failed: {error}")
            if scheduled:
                return await self._refused(ctx, pr, f"the agent failed: {error}")
            return PlaybookResult(failed=f"the CI fix agent failed: {error}")
        ran = [
            f"- `{c.get('command')}`: "
            + (
                "refused"
                if c.get("refused")
                else f"exit {c.get('exit_code')}"
                + (", timed out" if c.get("timed_out") else "")
            )
            for c in commands
        ]
        if not changes.files:
            if scheduled:
                return await self._refused(
                    ctx,
                    pr,
                    "the agent changed nothing"
                    + (f": {clip(account, 400)}" if account else ""),
                )
            return PlaybookResult(
                result={
                    "skipped": "the agent changed nothing",
                    "summary": clip(account, 2000),
                    "commands": ran,
                    **({"tested_on": lab, "commit": pr.head_sha} if ran else {}),
                }
            )
        if described is not None and described.ok and described.structured is not None:
            fix = FixResult.model_validate(described.structured)
        else:
            fix = FixResult(
                title=f"Fix failing CI on #{pr.number}",
                summary=clip(account, 8000) or "Fixes for the failing CI jobs.",
            )
        lines = [fix.summary, ""]
        lines += [f"- {f.id}: {f.change}" for f in fix.fixed]
        if fix.skipped:
            lines += ["", "Not changed:"] + [
                f"- {f.id}: {f.reason}" for f in fix.skipped
            ]
        lines += ["", f"For #{pr.number}, from its CI at {short_sha(pr.head_sha)}."]
        outcome = {
            "files": changes.files,
            "fixed": [f.id for f in fix.fixed],
            "commands": ran,
            "summary": clip(account, 2000),
            **({"tested_on": lab, "commit": pr.head_sha} if ran else {}),
        }
        if scheduled:
            beyond = (
                resolve_all_out_of_scope(changes.files, pr.paths, observations, names)
                if resolve_all
                else sorted(set(changes.files) - static_files(observations, names))
            )
            size = changed_lines(changes.patch)
            if not beyond and size <= auto_push_max_lines:
                lines += [
                    "",
                    f"Pushed by the merge schedule for {by}, who scheduled the PR.",
                ]
                fallback_title = (
                    f"Fix failing CI on #{pr.number}"
                    if resolve_all
                    else f"Fix lint on #{pr.number}"
                )
                action = make_action(
                    ActionKind.PR_FIX,
                    pr.repo,
                    FixPrPayload(
                        title=fix.title.strip()[:120] or fallback_title,
                        body="\n".join(lines).strip(),
                        patch=changes.patch,
                        base_sha=pr.head_sha,
                        files=changes.files,
                        findings=[f.id for f in fix.fixed] or sorted(names),
                        runtime=answer.runtime,
                        requested_by=by,
                        target="branch",
                        schedule_fix=True,
                        target_jobs=sorted(names),
                    ),
                    number=pr.number,
                    head_sha=pr.head_sha,
                    # One per schedule of the PR and head.
                    discriminator=f"schedule:{armed}:fix:{pr.head_sha[:12]}",
                    rationale=(
                        f"fixes {', '.join(sorted(names))} in {size} lines; "
                        f"scheduled by {by}"
                        if resolve_all
                        else f"fixes what {', '.join(sorted(names))} reports, in "
                        f"{size} lines; scheduled by {by}"
                    ),
                    draft_for=by,
                    provenance=Provenance(requested_by=by, scheduled_by=by),
                )
                await self._noted(ctx, pr, "proposed", action_id=action.id)
                return PlaybookResult(
                    actions=[action], events=[self._wake(pr)], result=outcome
                )
            why = (
                (
                    f"its fix touches files outside the PR's scope ({', '.join(beyond[:5])})"
                    if resolve_all
                    else f"its fix also changes {', '.join(beyond[:5])}, which the static "
                    "checks do not name"
                )
                if beyond
                else f"its fix changes {size} lines, more than the "
                f"{auto_push_max_lines} the schedule pushes by itself"
            )
            await self._noted(
                ctx, pr, "refused", f"{why}; it waits for {by} under Approvals"
            )
        action = make_action(
            ActionKind.PR_FIX,
            pr.repo,
            FixPrPayload(
                title=fix.title.strip()[:120] or f"Fix failing CI on #{pr.number}",
                body="\n".join(lines).strip(),
                patch=changes.patch,
                base_sha=pr.head_sha,
                files=changes.files,
                findings=[f.id for f in fix.fixed] or sorted(names),
                runtime=answer.runtime,
                requested_by=by,
            ),
            number=pr.number,
            head_sha=pr.head_sha,
            discriminator=f"req:{request.id}",
            rationale=f"fixes for failing CI, asked by {by}"
            + (f"; tested with {len(ran)} commands on a test machine" if ran else ""),
            draft_for=by,
        )
        return PlaybookResult(
            actions=[action],
            events=[self._wake(pr)] if scheduled else [],
            result=outcome,
        )

    async def _for_branch_ci(
        self, ctx: PlaybookContext, request: Event
    ) -> PlaybookResult:
        """Fix failing CI on a repository's default branch and draft a ``pr.fix``
        proposal (``number=None``) that opens a new PR from the approver's personal fork."""
        profile = ctx.require_profile()
        assert request.repo
        repo = profile.repo
        by = str(request.payload["by"])
        ctx.requested_by = by
        ctx.agent = request.payload.get("agent") or None
        ctx.trusted_input = by in profile.people.team or (
            await ctx.permission(by)
        ).at_least(profile.people.team_min_permission)

        info = await ctx.forge.get_repo(repo)
        branch = info.default_branch or "main"
        sha = (
            request.sha
            or info.default_branch_sha
            or await ctx.forge.default_branch_sha(repo)
        )
        all_checks = await ctx.forge.commit_checks(repo, sha)
        failed = branch_failing_checks(all_checks, profile)
        chosen = set(request.payload.get("jobs") or [])
        if chosen:
            failed = [c for c in failed if c.name in chosen]
        if not failed:
            return PlaybookResult(
                result={"skipped": f"no CI job failed on {branch} at {short_sha(sha)}"}
            )

        jobs = [
            f"- {c.workflow + ' / ' if c.workflow else ''}{c.name}: {c.conclusion}"
            + (f" (run {c.run_id})" if c.run_id else "")
            for c in failed
        ]
        names = {c.name for c in failed}

        session_id: str | None = None
        machine_note = ""
        lab_action = str(request.payload.get("lab_action") or "")
        if lab_action:
            record = await ctx.store.get_action(lab_action)
            if record is not None and record.status in (
                ActionStatus.NEW,
                ActionStatus.PROPOSED,
                ActionStatus.QUEUED,
                ActionStatus.INTENT,
            ):
                return PlaybookResult(
                    wait=Wait(
                        kinds=[EventKind.ACTION_EXECUTED, EventKind.ACTION_FAILED],
                        seconds=6 * 3600,
                        reason="waiting for the test machine's session to open",
                        action_ids=[lab_action],
                    ),
                    result={"action": lab_action},
                )
            session_id, machine_note = self._session(record)

        observations = [
            o
            for o in await ctx.store.list_ci_observations(repo, sha=sha)
            if o.number is None
        ]
        found = diagnoses(observations, names)

        log_excerpts: list[str] = []
        for c in failed[:6]:
            try:
                raw_log = await ctx.ci.log_of(repo, c)
            except Exception:
                raw_log = None
            text = excerpt(raw_log) if raw_log else (c.summary or "").strip()
            if text:
                log_excerpts.append(f"{c.name}:\n{text[-15_000:]}")
        logs_text = "\n\n".join(log_excerpts)

        recent_prs_text = ""
        raw_snap = await ctx.store.get_state(branch_ci_state_key(repo))
        if isinstance(raw_snap, dict):
            try:
                snap = BranchCiSnapshot.model_validate(raw_snap)
                if snap.recent_merged_prs:
                    recent_prs_text = (
                        "Recently merged PRs on this branch:\n"
                        + "\n".join(
                            f"- #{m.number} {m.title} (by @{m.author})"
                            for m in snap.recent_merged_prs[:5]
                        )
                    )
            except Exception:
                recent_prs_text = ""

        workdir = await ctx.prepare_workdir(repo, None, sha, branch)
        answer = described = None
        commands: list[dict[str, Any]] = []
        token = (
            ctx.lab_sessions.token(session_id)
            if session_id and ctx.lab_sessions is not None
            else None
        )
        lab = str(request.payload.get("lab") or "")
        try:
            if token and ctx.lab_sessions is not None and session_id:
                ctx.lab_sessions.allow_sync(session_id, workdir)
            note = str(request.payload.get("note") or "").strip()
            machine = ctx.service.machines.get(lab) if token else None
            prompt = "\n\n".join(
                part
                for part in [
                    BRANCH_FIX_CI.format(
                        repo=repo,
                        branch=branch,
                        sha=short_sha(sha),
                        who=f"{by}, a maintainer",
                        read_log=_read_log(repo),
                        test=ON_MACHINE.format(lab=lab) if token else NO_MACHINE,
                        public_language=profile.languages.public,
                    ),
                    machine_note,
                    f"The environment and rules of {lab}, from its maintainers; follow "
                    f"them:\n{machine.description.strip()}"
                    if machine and machine.description.strip()
                    else "",
                    work_lessons_block(
                        await ctx.knowledge.agent_lessons(
                            repo, [lab] if token and lab else []
                        )
                    ),
                    f"Failed CI jobs on `{branch}` at `{short_sha(sha)}`:\n"
                    + "\n".join(jobs),
                    untrusted("branch.recent_prs", recent_prs_text, 4_000)
                    if recent_prs_text
                    else "",
                    "The service's diagnosis of them:\n"
                    + untrusted("ci.diagnosis", found, 12_000)
                    if found
                    else "",
                    "Failed CI job log excerpts:\n"
                    + untrusted("ci.logs", logs_text, 40_000)
                    if logs_text
                    else "",
                    f"What {by} added: " + untrusted("maintainer.note", note, 2000)
                    if note
                    else "",
                ]
                if part
            )
            seconds = 2400
            if token and ctx.lab_sessions is not None and session_id:
                seconds = (
                    max(seconds, ctx.lab_sessions.hard_seconds_left(session_id))
                    + SESSION_GRACE_SECONDS
                )
            answer = await ctx.ask(
                AgentTask(
                    kind=TaskKind.FIX,
                    prompt=prompt,
                    workdir=workdir,
                    mode="workspace_write",
                    skill_dirs=ctx.skill_dirs(),
                    repo=repo,
                    min_timeout_seconds=seconds,
                    lab_session=token,
                    env={"AM_LAB_SOCKET": str(ctx.service.lab_socket or "")}
                    if token
                    else {},
                )
            )
            account = checkout_paths(answer.text.strip(), workdir) if answer.ok else ""
            await ctx.keep_work_session(answer, workdir)
            changes = await ctx.workspace.changes(workdir)
            if answer.ok and changes.files:
                described = await ctx.ask(
                    AgentTask(
                        kind=TaskKind.FIX,
                        prompt="\n\n".join(
                            [
                                DESCRIBE.format(
                                    public_language=profile.languages.public
                                ),
                                f"The agent was asked to fix these failed CI jobs on `{branch}`; "
                                "use each job's name as its id:\n" + "\n".join(jobs),
                                *(
                                    [untrusted("agent.account", account, 12_000)]
                                    if account
                                    else []
                                ),
                                untrusted("fix.diff", changes.patch, 60_000),
                                schema_hint(FixResult.model_json_schema()),
                            ]
                        ),
                        workdir=workdir,
                        mode="read_only",
                        repo=repo,
                        untrusted_input=True,
                    ),
                    FixResult,
                )
        finally:
            keep = keeps_session(ctx, answer)
            await ctx.release_workdir(workdir, keep=keep)
            if session_id and ctx.lab_sessions is not None:
                if keep:
                    await ctx.lab_sessions.stop_processes(session_id)
                else:
                    closed = await ctx.lab_sessions.close(session_id)
                    commands = list((closed or {}).get("commands") or [])

        if answer is None or not answer.ok:
            error = answer.error if answer else "no answer"
            if answer is not None and may_succeed_later(answer):
                raise RuntimeError(f"the branch CI fix agent failed: {error}")
            return PlaybookResult(failed=f"the branch CI fix agent failed: {error}")

        ran = [
            f"- `{c.get('command')}`: "
            + (
                "refused"
                if c.get("refused")
                else f"exit {c.get('exit_code')}"
                + (", timed out" if c.get("timed_out") else "")
            )
            for c in commands
        ]
        if not changes.files:
            return PlaybookResult(
                result={
                    "branch": branch,
                    "skipped": "the agent changed nothing",
                    "summary": clip(account, 2000),
                    "commands": ran,
                    **({"tested_on": lab, "commit": sha} if ran else {}),
                }
            )
        if described is not None and described.ok and described.structured is not None:
            fix = FixResult.model_validate(described.structured)
        else:
            fix = FixResult(
                title=f"Fix failing CI on {branch}",
                summary=clip(account, 8000)
                or f"Fixes for failing CI jobs on {branch}.",
            )
        lines = [fix.summary, ""]
        lines += [f"- {f.id}: {f.change}" for f in fix.fixed]
        if fix.skipped:
            lines += ["", "Not changed:"] + [
                f"- {f.id}: {f.reason}" for f in fix.skipped
            ]
        lines += ["", f"Fixes failing CI on `{branch}` at `{short_sha(sha)}`."]
        draft = bool(request.payload.get("draft", False))
        action = make_action(
            ActionKind.PR_FIX,
            repo,
            FixPrPayload(
                title=fix.title.strip()[:120] or f"Fix failing CI on {branch}",
                body="\n".join(lines).strip(),
                patch=changes.patch,
                base_sha=sha,
                base_ref=branch,
                target="pr",
                draft=draft,
                files=changes.files,
                findings=[f.id for f in fix.fixed] or sorted(names),
                runtime=answer.runtime,
                requested_by=by,
            ),
            number=None,
            head_sha=sha,
            discriminator=f"branch-ci:req:{request.id}",
            rationale=f"fix failing CI on {branch} ({short_sha(sha)}), asked by {by}"
            + (f"; tested with {len(ran)} commands on a test machine" if ran else ""),
            draft_for=by,
            provenance=Provenance(requested_by=by),
        )
        return PlaybookResult(
            actions=[action],
            result={
                "branch": branch,
                "sha": sha,
                "files": changes.files,
                "fixed": [f.id for f in fix.fixed],
                "commands": ran,
                "summary": clip(account, 2000),
                **({"tested_on": lab, "commit": sha} if ran else {}),
            },
        )

    async def _for_service_pr(
        self, ctx: PlaybookContext, request: Event
    ) -> PlaybookResult:
        """Diagnose and fix failing CI on a self-improvement PR (``am/self/*``) on
        ``code_repo``, verify with the service's own checks, and draft a
        ``code.update`` proposal for the owner to review and push."""
        code_repo = ctx.service.code_repo
        assert request.repo and request.number
        if not code_repo or request.repo != code_repo:
            return PlaybookResult(failed="not the service's code repository")
        by = str(request.payload["by"])
        ctx.requested_by = by
        ctx.agent = request.payload.get("agent") or None
        pr = await ctx.forge.get_pr(code_repo, request.number)
        if pr is None or pr.state != PrState.OPEN:
            return PlaybookResult(result={"skipped": "the PR is not open"})
        if not pr.head_ref.startswith("am/self/") or pr.head_repo not in (
            None,
            "",
            code_repo,
        ):
            return PlaybookResult(
                failed=f"{pr.repo}#{pr.number} is not a self-improvement PR"
            )
        chosen = set(request.payload.get("jobs") or [])
        failed = _service_failed_checks(pr, chosen)
        if not failed:
            return PlaybookResult(result={"skipped": "no CI job failed at its head"})
        jobs = [
            f"- {c.workflow + ' / ' if c.workflow else ''}{c.name}: {c.conclusion}"
            + (f" (run {c.run_id})" if c.run_id else "")
            for c in failed
        ]
        names = {c.name for c in failed}
        logs = await _service_pr_logs(ctx, pr, failed)
        ctx.trusted_input = True
        default_branch = ctx.service.code_branch
        mirror = effective_pypi_mirror(ctx.service.pypi_mirror)
        task_env = pypi_env(mirror) if mirror else {}
        note = str(request.payload.get("note") or "").strip()
        workdir = await ctx.prepare_workdir(
            pr.repo, pr.number, pr.head_sha, default_branch
        )
        work = None
        try:
            if mirror:
                await sync_with_mirror(ctx, workdir, mirror)
            prompt = "\n\n".join(
                part
                for part in [
                    SERVICE_FIX_CI.format(
                        repo=pr.repo,
                        number=pr.number,
                        branch=pr.head_ref,
                        who=by,
                        read_log=_read_log(pr.repo),
                    ),
                    "Failed CI jobs at the PR's head "
                    f"{short_sha(pr.head_sha)}:\n" + "\n".join(jobs),
                    "Excerpts of the failed jobs' logs:\n"
                    + untrusted("ci.logs", logs, 40_000)
                    if logs
                    else "",
                    f"What {by} added: " + untrusted("maintainer.note", note, 2000)
                    if note
                    else "",
                    pr_block(pr),
                    forge_note(pr),
                ]
                if part
            )
            work = await ctx.ask(
                AgentTask(
                    kind=TaskKind.SELF_IMPROVE,
                    prompt=prompt,
                    workdir=workdir,
                    mode="workspace_write",
                    repo=pr.repo,
                    pr=pr.number,
                    env=task_env,
                )
            )
            if not work.ok:
                if may_succeed_later(work):
                    raise RuntimeError(f"the CI fix agent failed: {work.error}")
                return PlaybookResult(failed=f"the CI fix agent failed: {work.error}")
            account = checkout_paths(work.text.strip(), workdir)
            await ctx.keep_work_session(work, workdir)
            changes = await ctx.workspace.changes(workdir)
            if not changes.files or not changes.patch.strip():
                return PlaybookResult(
                    result={
                        "skipped": "the agent changed nothing",
                        "summary": clip(account, 2000),
                    }
                )
            checks = await run_checks(ctx, workdir, mirror=mirror)
            repairs = 0
            tried: set[str] = set()
            repair_request = (
                f"Fix the failing CI jobs on {pr.repo}#{pr.number}: "
                + ", ".join(sorted(names))
                + (f"\n\nAdditional note from {by}: {note}" if note else "")
            )
            while failed_checks(checks) and repairs < MAX_REPAIRS:
                if repairs and check_failures(checks) == tried:
                    break
                tried = check_failures(checks)
                repairs += 1
                fixed = await ctx.ask(
                    AgentTask(
                        kind=TaskKind.SELF_IMPROVE,
                        prompt=_repair_prompt(repair_request, checks),
                        workdir=workdir,
                        mode="workspace_write",
                        repo=pr.repo,
                        pr=pr.number,
                        env=task_env,
                    ),
                    after=work,
                )
                if not fixed.ok:
                    break
                work = fixed
                account = checkout_paths(fixed.text.strip(), workdir) or account
                await ctx.keep_work_session(work, workdir)
                checks = await run_checks(ctx, workdir, mirror=mirror)
            if failed_checks(checks):
                changes = await ctx.workspace.changes(workdir)
                failing = ", ".join(failed_checks(checks))
                tries = f"{repairs + 1} {'tries' if repairs else 'try'}"
                return PlaybookResult(
                    failed=f"checks still fail after {tries}: {failing}",
                    result={
                        "files": changes.files,
                        "failed": failed_checks(checks),
                        "summary": clip(account, 2000),
                    },
                )
            changes = await ctx.workspace.changes(workdir)
            if not changes.files or not changes.patch.strip():
                return PlaybookResult(
                    result={
                        "skipped": "the agent changed nothing",
                        "summary": clip(account, 2000),
                    }
                )
            described = await ctx.ask(
                AgentTask(
                    kind=TaskKind.SELF_IMPROVE,
                    prompt="\n\n".join(
                        [
                            DESCRIBE.format(public_language="en"),
                            "The agent was asked to fix these failed CI jobs; "
                            "use each job's name as its id:\n" + "\n".join(jobs),
                            *(
                                [untrusted("agent.account", account, 12_000)]
                                if account
                                else []
                            ),
                            untrusted("fix.diff", changes.patch, 60_000),
                            schema_hint(FixResult.model_json_schema()),
                        ]
                    ),
                    workdir=workdir,
                    mode="read_only",
                    repo=pr.repo,
                    pr=pr.number,
                ),
                FixResult,
            )
        finally:
            await ctx.release_workdir(workdir, keep=keeps_session(ctx, work))

        if described.ok and described.structured is not None:
            fix = FixResult.model_validate(described.structured)
        else:
            fix = FixResult(
                title=f"fix(self): fix failing CI on #{pr.number}",
                summary=clip(account, 8000) or "Fixes for the failing CI jobs.",
            )
        title = _title(
            fix.title.strip() or f"fix(self): fix failing CI on #{pr.number}"
        )
        lines = [fix.summary, ""]
        lines += [f"- {f.id}: {f.change}" for f in fix.fixed]
        if fix.skipped:
            lines += ["", "Not changed:"] + [
                f"- {f.id}: {f.reason}" for f in fix.skipped
            ]
        lines += [
            "",
            "## Checks",
            *(
                format_check(name, " ".join(argv), result)
                for name, argv, result in checks
            ),
            "",
            f"For #{pr.number}, from its CI at {short_sha(pr.head_sha)}.",
        ]
        action = make_action(
            ActionKind.CODE_UPDATE,
            pr.repo,
            CodeUpdatePayload(
                base_ref=pr.base_ref or default_branch,
                title=title,
                body="\n".join(lines).strip(),
                patch=changes.patch,
                base_sha=pr.head_sha,
                files=changes.files,
                runtime=work.runtime,
                requested_by=by,
            ),
            number=pr.number,
            head_sha=pr.head_sha,
            discriminator=f"fix-ci:{request.id}",
            rationale=(
                f"fixes failing CI ({', '.join(sorted(names))}) on #{pr.number}, "
                f"asked by {by}"
            ),
            draft_for=by,
            provenance=Provenance(requested_by=by),
        )
        return PlaybookResult(
            actions=[action],
            result={
                "files": changes.files,
                "fixed": [f.id for f in fix.fixed],
                "repairs": repairs,
                "summary": clip(account, 2000),
            },
        )

    @staticmethod
    def _wake(pr: PrSnapshot) -> Event:
        """Wakes the PR's merge job to read how the schedule's fix went."""
        return Event(
            kind=EventKind.MERGE_QUEUE,
            repo=pr.repo,
            number=pr.number,
            payload={"after": "fix"},
        )

    async def _noted(
        self,
        ctx: PlaybookContext,
        pr: PrSnapshot,
        outcome: str,
        why: str = "",
        action_id: str = "",
    ) -> None:
        await ctx.store.set_state(
            fix_key(pr.repo, pr.number),
            {
                "sha": pr.head_sha,
                "outcome": outcome,
                "why": why,
                "action_id": action_id,
                "at": ctx.clock.now().isoformat(),
                "job": ctx.job.id,
            },
        )

    async def _refused(
        self, ctx: PlaybookContext, pr: PrSnapshot, why: str
    ) -> PlaybookResult:
        """The schedule's fix is not made: note why and wake the merge job."""
        await self._noted(ctx, pr, "refused", why)
        return PlaybookResult(events=[self._wake(pr)], result={"refused": why})

    @staticmethod
    def _session(record: ActionRecord | None) -> tuple[str | None, str]:
        """The open session from the approved ``lab.reproduce``, or None with why
        the fix goes on without a machine."""
        if record is None:
            return None, "The test machine's session was not found; work without it."
        if record.status != ActionStatus.EXECUTED:
            return None, (
                f"The test machine's session did not open ({record.status}"
                + (f": {record.error}" if record.error else "")
                + "); work without it."
            )
        outcome = record.external_ref
        if outcome.get("error") or outcome.get("deferred") or outcome.get("refused"):
            why = (
                outcome.get("error") or outcome.get("reason") or outcome.get("refused")
            )
            return None, f"The test machine could not be used ({why}); work without it."
        session = str(outcome.get("session") or "")
        return (
            session or None
        ), "" if session else "No session opened; work without it."
