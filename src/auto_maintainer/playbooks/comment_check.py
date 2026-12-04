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

"""Comment checks (design 5.5): whether a PR's open review comments are addressed
by its code now, for its review progress.

``CommentCheckPlaybook`` gathers each comment thread, the path-scoped changes to
its file since the comment's original commit, other PR files changed since then,
and the code around its line at the PR's head; one quick agent run in the read-only
checkout judges each batch and may inspect files or git history when a fix lives
elsewhere in the file, in another file, or on shifted lines. It posts nothing: the
results go to the store (``domain/review_progress.checks_key``), where the PR's
review progress counts a comment found addressed as fixed. A check runs when
someone asks on the dashboard (``comments.check``, for some comments or all) or
from ``CommentScan`` on the repository's ``review.comments.schedule``; never on
each push. A periodic check carries forward comments when no PR file changed since
their last check (or an already-addressed comment whose own file did not change),
while re-checking unaddressed comments whenever any PR file changed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from ..domain.agents import AgentTask, TaskKind
from ..domain.events import Event, EventKind
from ..domain.profile import RepoProfile
from ..domain.review_progress import CommentCheck, checks_key, load_checks
from ..domain.scoring import priority_key
from ..domain.snapshot import PrSnapshot, PrState, ReviewThread
from .base import Playbook, PlaybookContext, PlaybookResult, in_scope
from .evaluate import rubric_of
from .prompts import checkout_line, schema_hint, untrusted
from .review_scan import scan_due

SCAN_STATE = "comment_scan:{repo}"
CONTEXT_LINES = 25
MAX_PROMPT_COMMITS = 40


class CheckedComment(BaseModel):
    id: str
    summary: str = Field(max_length=200)
    """What the comment asks, in one line."""
    status: Literal["addressed", "partly", "open", "unclear"]
    reason: str = Field(default="", max_length=400)
    fixed_in: str | None = None
    """The commit that addressed it, when the changes show which."""


class CommentCheckResult(BaseModel):
    items: list[CheckedComment] = Field(default_factory=list)


def open_threads(pr: PrSnapshot) -> list[ReviewThread]:
    """The PR's unresolved review threads someone other than its author opened."""
    author = pr.author.lower()
    return [
        t
        for t in pr.threads
        if not t.is_resolved and t.comments and t.comments[0].author.lower() != author
    ]


def _unchanged(
    thread: ReviewThread,
    old: CommentCheck,
    changed: set[str] | None,
) -> bool:
    """Whether a previously checked comment can keep its result at the new head."""
    if changed is None:
        return False
    if not changed:
        return True
    return (
        old.status == "addressed"
        and thread.path is not None
        and thread.path not in changed
    )


def _around(workdir: Path, path: str | None, line: int | None) -> str:
    """The code around ``line`` of ``path`` at the checkout, numbered."""
    if not path:
        return ""
    target = (workdir / path).resolve()
    if not target.is_relative_to(workdir.resolve()) or not target.is_file():
        return "(the file is not at the head any more)"
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    if line is None:
        if len(lines) <= CONTEXT_LINES * 2:
            return "\n".join(f"{i + 1:>5}  {text}" for i, text in enumerate(lines))
        return (
            f"(lines shifted; {len(lines)} lines at head — "
            f"read `{path}` in the checkout if needed)"
        )
    start = max(0, line - 1 - CONTEXT_LINES)
    end = min(len(lines), line + CONTEXT_LINES)
    return "\n".join(f"{i + 1:>5}  {lines[i]}" for i in range(start, end))


class CommentCheckPlaybook(Playbook):
    name = "comment_check"
    triggers = (EventKind.COMMENT_CHECK,)
    pool = "agent"

    def key(self, event: Event) -> str:
        return f"comment_check:{event.repo}#{event.number}:{event.id}"

    async def run(self, ctx: PlaybookContext, event: Event) -> PlaybookResult:
        profile = ctx.require_profile()
        assert event.repo and event.number is not None
        by = event.payload.get("by")
        if by:
            ctx.requested_by = str(by)
        pr = await ctx.forge.get_pr(event.repo, event.number)
        if pr is None or pr.state != PrState.OPEN:
            return PlaybookResult(result={"skipped": "the PR is not open"})
        ctx.trusted_input = await ctx.author_is_team(pr)
        wanted = set(event.payload.get("thread_ids") or [])
        key = checks_key(pr.repo, pr.number)
        known = load_checks(await ctx.store.get_state(key))
        threads = [t for t in open_threads(pr) if not wanted or t.id in wanted]
        if not wanted:
            # Nobody named comments: read again only what changed since its check.
            threads = [
                t
                for t in threads
                if t.id not in known or known[t.id].head_sha != pr.head_sha
            ]
        batch = profile.review.comments.max_comments
        if not threads:
            return PlaybookResult(result={"skipped": "no open comment to check"})

        info = await ctx.forge.get_repo(pr.repo)
        workdir = Path(
            await ctx.workspace.prepare(
                pr.repo, pr.number, pr.head_sha, info.default_branch
            )
        )
        checked = dict(known)
        found: list[CommentCheck] = []
        live = {t.id for t in pr.threads}

        async def save() -> None:
            await ctx.store.set_state(
                key,
                {k: v.model_dump(mode="json") for k, v in checked.items() if k in live},
            )

        scope_paths = sorted({*pr.paths, *(t.path for t in threads if t.path)})

        try:
            changed_cache: dict[str, set[str] | None] = {}
            file_diffs: dict[tuple[str, str], str] = {}

            async def changed_since(base: str) -> set[str] | None:
                if base not in changed_cache:
                    files = await ctx.workspace.changed_files(
                        workdir,
                        base,
                        pr.head_sha,
                        paths=scope_paths or None,
                    )
                    changed_cache[base] = set(files) if files is not None else None
                return changed_cache[base]

            async def file_diff(base: str, path: str | None) -> str:
                if not path:
                    return ""
                pair = (base, path)
                if pair not in file_diffs:
                    file_diffs[pair] = await ctx.workspace.diff(
                        workdir, base, pr.head_sha, paths=[path]
                    )
                return file_diffs[pair]

            if not wanted:
                # A comment checked before keeps its result at this head when no PR
                # file changed since, or when it was already addressed and its own
                # file did not change. Unaddressed comments are re-checked whenever
                # any PR file changed so cross-file fixes are picked up.
                kept, carried = [], 0
                for t in threads:
                    old = known.get(t.id)
                    if old is not None and _unchanged(
                        t, old, await changed_since(old.head_sha)
                    ):
                        checked[t.id] = old.model_copy(update={"head_sha": pr.head_sha})
                        carried += 1
                    else:
                        kept.append(t)
                if carried:
                    await save()
                # On its own the check reads at most ``batch`` per run; the comments
                # a person named are all checked, ``batch`` at a time.
                threads = kept[:batch]
                if not threads:
                    return PlaybookResult(
                        result={
                            "skipped": "no relevant file changed since its check",
                            "carried": carried,
                        }
                    )

            for start in range(0, len(threads), batch):
                part = threads[start : start + batch]
                ids = {f"c{i}": t for i, t in enumerate(part, 1)}
                answer = await ctx.ask(
                    AgentTask(
                        kind=TaskKind.COMMENT_CHECK,
                        prompt=await _prompt(
                            ids,
                            file_diff,
                            changed_since,
                            workdir,
                            info.default_branch,
                            pr,
                            profile,
                        ),
                        workdir=workdir,
                        mode="read_only",
                        output_schema=CommentCheckResult.model_json_schema(),
                        repo=pr.repo,
                        pr=pr.number,
                        budget="quick",
                    ),
                    CommentCheckResult,
                )
                if not answer.ok or answer.structured is None:
                    raise RuntimeError(f"the comment check failed: {answer.error}")
                result = CommentCheckResult.model_validate(answer.structured)
                now: datetime = ctx.clock.now()
                for item in result.items:
                    thread = ids.get(item.id)
                    if thread is None:
                        continue
                    checked[thread.id] = CommentCheck(
                        thread_id=thread.id,
                        status=item.status,
                        summary=" ".join(item.summary.split())[:200],
                        reason=" ".join(item.reason.split())[:400],
                        fixed_in=item.fixed_in,
                        head_sha=pr.head_sha,
                        checked_at=now,
                    )
                    found.append(checked[thread.id])
                # Each batch shows on the dashboard as soon as it is done.
                await save()
        finally:
            await ctx.workspace.release(workdir)
        return PlaybookResult(
            result={
                "checked": len(found),
                "addressed": sum(1 for c in found if c.status == "addressed"),
            }
        )


async def _prompt(
    ids: dict[str, ReviewThread],
    file_diff: Callable[[str, str | None], Awaitable[str]],
    changed_since: Callable[[str], Awaitable[set[str] | None]],
    workdir: Path,
    default_branch: str,
    pr: PrSnapshot,
    profile: RepoProfile,
) -> str:
    """What the agent reads to check the comments ``ids`` against the code now."""
    blocks = []
    for cid, t in ids.items():
        orig_sha = t.comments[0].commit_sha
        since = orig_sha or f"origin/{default_branch}"
        since_label = orig_sha[:12] if orig_sha else f"origin/{default_branch}"
        change = await file_diff(since, t.path)
        changed_files = await changed_since(since)
        other_changed = (
            sorted(p for p in changed_files if p != t.path) if changed_files else []
        )
        talk = "\n\n".join(f"{c.author}: {c.body}" for c in t.comments)
        parts = [
            f"### Item {cid}: {t.path or '(no file)'}"
            f"{f':{t.line}' if t.line else ' (lines changed since)'}"
            f" (comment commit: {since_label})",
            untrusted(f"{cid}.comments", talk, 3000),
            untrusted(
                f"{cid}.changes_since_comment",
                change or "(this file did not change since the comment)",
                6000,
            ),
        ]
        if other_changed:
            parts.append(
                untrusted(
                    f"{cid}.other_changed_files",
                    "\n".join(other_changed),
                    2000,
                )
            )
        parts.append(
            untrusted(
                f"{cid}.code_now",
                _around(workdir, t.path, t.line) or "(not shown)",
                4000,
            )
        )
        blocks.append("\n".join(parts))

    pr_files = "\n".join(
        f"{f.change_type.lower():9} {f.path} (+{f.additions}/-{f.deletions})"
        for f in pr.files
    )
    recent_commits = pr.commits[-MAX_PROMPT_COMMITS:]
    commit_lines = [f"{c.sha[:7]} {c.subject}" for c in recent_commits]
    if len(pr.commits) > MAX_PROMPT_COMMITS:
        commit_lines.insert(
            0,
            f"(showing the last {MAX_PROMPT_COMMITS} of {len(pr.commits)} commits)",
        )
    pr_commits = "\n".join(commit_lines)
    header = [
        "Reviewers left these comments on a pull request. For each item, say "
        "in one line (at most 100 characters) what the comment asks, then "
        "whether the code as it is now does it: `addressed` (it does, or the "
        "concern no longer applies), `partly`, `open` (not yet), or "
        "`unclear` (a question or discussion the code cannot settle). Give a "
        "one-line reason, and for `addressed` the commit that did it when the "
        "changes show it.",
        f"{checkout_line(pr.head_sha, default_branch)} "
        "Start from the excerpts below. When an excerpt does not settle an "
        "item — for instance, a fix may live elsewhere in the same file, in "
        "another file of the PR, across earlier commits, or lines shifted or "
        "the file was moved or deleted — read files or run read-only git "
        "commands (`git diff`, `git log`, `git show`, `git grep`) in the "
        "working directory to verify before marking it `open`, `partly`, or "
        "`unclear`. Do not run tests, builds, scripts, or the PR's code; do "
        "not ask questions, post, push, or edit files.",
        f"Write the summaries and reasons in {profile.languages.internal}.",
        f"Head: {pr.head_sha}.",
    ]
    if pr_files:
        header.append(untrusted("pr.files", pr_files, 8_000))
    if pr_commits:
        header.append(untrusted("pr.commits", pr_commits, 4_000))
    return "\n\n".join(
        [
            *header,
            *blocks,
            schema_hint(CommentCheckResult.model_json_schema()),
        ]
    )


class CommentScan(Playbook):
    """The periodic comment check: open PRs with unresolved comments that were not
    checked at their head, highest priority first, at most
    ``review.comments.max_prs`` at a time."""

    name = "comment_scan"
    triggers = ()
    tick_names = ("comment_check",)

    def key(self, event: Event) -> str:
        return f"comment_scan:{event.repo}:{event.id}"

    async def run(self, ctx: PlaybookContext, event: Event) -> PlaybookResult:
        profile = ctx.require_profile()
        setting = profile.review.comments
        if setting.check != "scan":
            return PlaybookResult(result={"skipped": "checks run only when asked"})
        state_key = SCAN_STATE.format(repo=profile.repo)
        last_raw = await ctx.store.get_state(state_key)
        last = datetime.fromisoformat(last_raw) if last_raw else None
        now = ctx.clock.now()
        if not scan_due(setting.schedule, last, now):
            return PlaybookResult(result={"skipped": "not due"})
        rubric = rubric_of(profile)
        due = []
        for pr in await ctx.store.list_snapshots(profile.repo, open_only=True):
            if not in_scope(pr, profile):
                continue
            known = load_checks(
                await ctx.store.get_state(checks_key(pr.repo, pr.number))
            )
            if not any(
                t.id not in known or known[t.id].head_sha != pr.head_sha
                for t in open_threads(pr)
            ):
                continue
            evaluation = await ctx.store.get_evaluation(pr.repo, pr.number)
            due.append((priority_key(evaluation, rubric), pr))
        due.sort(key=lambda d: (d[0], -d[1].number))
        picked = [pr for _, pr in due[: setting.max_prs]]
        await ctx.store.set_state(state_key, now.isoformat())
        return PlaybookResult(
            events=[
                Event(
                    kind=EventKind.COMMENT_CHECK,
                    repo=pr.repo,
                    number=pr.number,
                    sha=pr.head_sha,
                    payload={"source": "scan"},
                    source="scan",
                )
                for pr in picked
            ],
            result={"checked": [pr.number for pr in picked], "due": len(due)},
        )
