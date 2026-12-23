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

"""Follow-up review (design 5.6): a fresh, independent full review of the PR in
turn 1 (unanchored by earlier findings), followed in the same session by turn 2
(``review_form``) which reconciles the independent report against still-open
earlier findings and returns ``FollowupResult``."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..domain.actions import (
    ActionHints,
    ActionKind,
    LabelPayload,
    ReviewPostPayload,
    ThreadReplyPayload,
    make_action,
)
from ..domain.agents import AgentTask, TaskKind
from ..domain.diffs import commentable
from ..domain.events import Event, EventKind
from ..domain.ids import same_commit, short_sha
from ..domain.markers import parse_markers
from ..domain.profile import RepoProfile
from ..domain.review import (
    BLOCKING_SEVERITIES,
    FollowupResult,
    ReviewState,
    classify_review_state,
    converged_recommendation,
    render_followup,
)
from ..domain.snapshot import (
    PrSnapshot,
    PrState,
    ReviewThread,
    ThreadComment,
    comment_excerpt,
    comment_url,
)
from .base import (
    PR_EVENTS,
    Playbook,
    PlaybookContext,
    PlaybookResult,
    in_scope,
    keeps_session,
    keeps_workdir_on_failure,
)
from .feedback import declined_labels, rejections_block, rejections_on
from .person_notes import load_notes, notes_block
from .prompts import (
    FOLLOWUP_DELTA_FORM,
    FOLLOWUP_FORM,
    NOTHING_RUNS,
    accepted_labels,
    checkout_line,
    forge_note,
    form_prompt,
    label_block,
    label_choices,
    own_review_skill,
    quality_block,
    recommendations_line,
    review_call,
    review_instructions_block,
    review_rules,
    untrusted,
    without_generated,
    work_lessons_block,
    writing_block,
)
from .requests import (
    FOLLOWUP_STATES,
    RECORDED,
    recorded_review,
    replaced,
    review_key,
    review_request,
    settle_delay,
    starts_review,
    supersede_older_reviews,
)
from .review import reproduction_record
from .review_form import fill_form, forget_report, keep_report, saved_report
from .review_session import (
    ReviewMachine,
    close,
    earlier_work,
    resolve_review_reproduction,
    review_machine,
    session_task_fields,
    stop_processes,
    testing_block,
)
from .translate import schedule_pretranslate_action

_FINDING_ID_RE = re.compile(r"^F(\d+)$", re.IGNORECASE)
_MARKER_ID_RE = re.compile(r"\*\*F(\d+)\s*·", re.IGNORECASE)

FOLLOWUP_DELTA_MAX_FILES = 5
"""Maximum non-generated files changed since ``previous_sha`` for
``review.followup_mode: auto`` to run a fast focused delta follow-up."""
FOLLOWUP_DELTA_MAX_LINES = 150
"""Maximum added+removed non-generated lines since ``previous_sha`` for
``review.followup_mode: auto`` to run a fast focused delta follow-up."""


def delta_diff_stats(diff_text: str) -> tuple[int, int]:
    """Count ``(files, changed_lines)`` in a unified diff (already filtered by
    ``without_generated``)."""
    files = 0
    lines = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            files += 1
        elif (line.startswith("+") and not line.startswith("+++")) or (
            line.startswith("-") and not line.startswith("---")
        ):
            lines += 1
    return files, lines


@dataclass(frozen=True)
class _PriorFindings:
    """Open earlier findings to reconcile in Stage 2, plus the next unused ``F<n>`` id
    and known severities by finding id (for convergence checks)."""

    text: str
    next_id: int
    structured: bool
    severities: dict[str, str]


class Followup(Playbook):
    name = "followup"
    triggers = (*PR_EVENTS, EventKind.DASHBOARD_COMMAND, EventKind.PR_COMMENT)
    pool = "agent"

    def accepts(self, event: Event, profile: RepoProfile | None) -> bool:
        return starts_review(event, profile)

    def key(self, event: Event) -> str:
        return review_key(self.name, event)

    async def run(self, ctx: PlaybookContext, wake: Event) -> PlaybookResult:
        profile = ctx.require_profile()
        # The request that started the job; later events (its session opening) wake it.
        event = Event.model_validate(ctx.job.events[0]) if ctx.job.events else wake
        assert event.repo and event.number
        request = review_request(event)
        if request is not None and request.manual:
            ctx.requested_by = request.by
            ctx.agent = request.agent
        resume_count = int(event.payload.get("resume_count") or 0)
        resumed_by = str(event.payload.get("resumed_by") or "") or None
        if event.payload.get("agent"):
            ctx.agent = str(event.payload["agent"])
        if resumed_by and (
            not ctx.requested_by or resumed_by.lower() != ctx.requested_by.lower()
        ):
            # A maintainer resuming someone else's or an automatic follow-up never
            # spends the original requester's personal agent account.
            ctx.requested_by = resumed_by
        ctx.service_account = event.payload.get("resume_account") == "service"
        manual = request is not None and request.manual
        if not manual and resume_count == 0:
            delay = settle_delay(event, ctx.job.created_at, ctx.clock.now())
            if delay is not None:
                return PlaybookResult(
                    result={"waiting": "for more pushes to settle"}, retry_after=delay
                )
        pr = await ctx.forge.get_pr(event.repo, event.number)
        if pr is None or pr.state != PrState.OPEN:
            return PlaybookResult(result={"skipped": "the PR is not open"})
        if not manual and replaced(event, pr.head_sha):
            return PlaybookResult(
                result={"skipped": "a newer push replaced the commit"}
            )
        if not manual and not in_scope(pr, profile):
            return PlaybookResult(result={"skipped": "out of scope"})
        if (
            request is not None
            and request.source == "comment"
            and not await ctx.may_command(request.by or "")
        ):
            return PlaybookResult(
                result={"skipped": "the commenter may not request reviews"}
            )
        if (
            request is None or request.source == "scan"
        ) and not profile.review.scan.followups:
            return PlaybookResult(
                result={
                    "skipped": "this repository does not re-review updated PRs on its own"
                }
            )
        if request is not None and (request.own or request.full):
            return PlaybookResult(
                result={
                    "skipped": "a full review asked for"
                    if request.full
                    else "a review of the person's own",
                    "handed_to": "review",
                }
            )
        ctx.trusted_input = await ctx.author_is_team(pr)
        cls = classify_review_state(
            pr,
            ctx.identities(),
            profile.comments.legacy_markers,
            profile.scope.include_drafts or manual,
            own_actions=ctx.own_reviews,
        )
        previous_sha = cls.reviewed_sha
        state = cls.state
        if not manual and state == ReviewState.NEW_REVIEW:
            # A review the service only recorded (nobody posted it) is what this
            # follows up, so a PR whose reviews nobody posts gets no new full review.
            recorded = await recorded_review(ctx.store, pr.repo, pr.number)
            if recorded is not None:
                previous_sha = recorded.action.head_sha
                state = (
                    ReviewState.UP_TO_DATE
                    if same_commit(previous_sha, pr.head_sha)
                    else ReviewState.FOLLOWUP_REVIEW
                )
        if state == ReviewState.UP_TO_DATE:
            return PlaybookResult(result={"skipped": "already reviewed at this head"})
        if state not in FOLLOWUP_STATES:
            return PlaybookResult(
                result={"skipped": f"state is {state}", "handed_to": "review"}
            )
        await supersede_older_reviews(ctx, pr.repo, pr.number, pr.head_sha)
        prior = await self._prior_findings(ctx, pr)

        info = await ctx.forge.get_repo(pr.repo)
        turned_down = await rejections_on(ctx.store, pr.repo, pr.number)
        declined = declined_labels(turned_down)
        choices = [
            c for c in label_choices(info.labels, profile, pr) if c not in declined
        ]
        limit = profile.review.max_suggested_labels
        # A report this job's agent wrote already needs only its form filled in.
        answer = await saved_report(ctx, pr.head_sha)
        machine = (
            ReviewMachine()
            if answer is not None
            else await review_machine(
                ctx,
                pr,
                profile,
                event.id,
                ctx.requested_by,
                timed_out=wake.kind == EventKind.JOB_TIMEOUT,
                resume_count=resume_count,
            )
        )
        if machine.wait is not None:
            return machine.wait
        workdir = await ctx.prepare_workdir(
            pr.repo, pr.number, pr.head_sha, info.default_branch
        )
        succeeded = False
        followup_scope: Literal["delta", "blind_full"] = "blind_full"
        delta_files: int | None = None
        delta_lines: int | None = None
        try:
            diff = without_generated(
                await ctx.workspace.diff(
                    workdir, f"origin/{info.default_branch}", pr.head_sha
                )
            )
            followup_scope, delta_files, delta_lines = await self._choose_scope(
                ctx, workdir, previous_sha, pr.head_sha, profile
            )
            if answer is None:
                answer = await ctx.ask(
                    AgentTask(
                        kind=TaskKind.FOLLOWUP,
                        prompt=await self._prompt(
                            ctx,
                            pr,
                            profile,
                            info.default_branch,
                            workdir,
                            machine,
                            scope=followup_scope,
                            previous_sha=previous_sha,
                            prior=prior,
                            approved=cls.state == ReviewState.APPROVED_NEW_COMMITS,
                            delta_files=delta_files,
                            delta_lines=delta_lines,
                            allow_auto_reproduce=bool(request and request.reproduce),
                        ),
                        workdir=workdir,
                        skill_dirs=ctx.skill_dirs(),
                        repo=pr.repo,
                        messages=True,
                        **session_task_fields(ctx, machine),
                    )
                )
                if not answer.ok:
                    raise RuntimeError(f"follow-up agent failed: {answer.error}")
                await keep_report(ctx, pr.head_sha, answer)
            await close(ctx, machine)
            await ctx.keep_work_session(answer, workdir)
            lessons = await ctx.knowledge.review_lessons(pr.repo, profile)
            review_kinds = {
                str(ActionKind.REVIEW_POST),
                str(ActionKind.REVIEW_UPDATE),
            }
            form_rejections = [
                r
                for r in turned_down
                if r.kind not in review_kinds or bool(r.reason.strip())
            ]
            since_line = (
                f"The PR was last reviewed at `{short_sha(previous_sha)}`; "
                f"`git diff {previous_sha}..HEAD` shows what changed since then.\n"
                if previous_sha
                else ""
            )
            if prior.text:
                prior_block = "Earlier open findings to reconcile:\n" + untrusted(
                    "earlier.findings", prior.text, 30_000
                )
            elif prior.structured:
                prior_block = (
                    "Earlier open findings to reconcile:\n"
                    "(none — no earlier findings remain open; leave `statuses` empty "
                    "and put every confirmed finding from your review into "
                    "`new_findings`.)"
                )
            else:
                prior_block = (
                    "Earlier open findings to reconcile:\n"
                    "(no structured findings recorded; if earlier review comments on "
                    "the PR have open findings, include their statuses, otherwise "
                    "leave `statuses` empty.)"
                )
            form_template = (
                FOLLOWUP_DELTA_FORM if followup_scope == "delta" else FOLLOWUP_FORM
            )
            result = await fill_form(
                ctx,
                answer,
                FollowupResult,
                form_prompt(
                    form_template.format(
                        since_line=since_line,
                        next_id=prior.next_id,
                        recommendations=recommendations_line(profile),
                    ),
                    answer.text,
                    [
                        prior_block,
                        label_block(choices, limit),
                        quality_block(profile, followup=True),
                        f"The maintainers' lessons for writing reviews of this repository:\n{lessons}"
                        if lessons
                        else "",
                        rejections_block(form_rejections),
                    ],
                ),
                workdir,
            )
            succeeded = True
        finally:
            # A run the job's next try (or the next start) picks up keeps its
            # worktree and session folder, while stopping any processes left running
            # on the test machine. A failing follow-up closes its lab session so GPUs
            # are freed, but keeps its local worktree for manual resume.
            keep = keeps_session(ctx, answer)
            keep_wd = keep or (not succeeded and keeps_workdir_on_failure(ctx))
            await ctx.release_workdir(workdir, keep=keep_wd)
            if keep:
                await stop_processes(ctx, machine)
            else:
                await close(ctx, machine)
        await forget_report(ctx)

        result.labels = accepted_labels(result.labels, choices, limit)
        open_prior = [s for s in result.statuses if s.status in ("open", "partial")]
        has_blocking_prior = any(
            prior.severities.get(s.id, "major") in BLOCKING_SEVERITIES
            for s in open_prior
        )
        has_blocking = has_blocking_prior or any(
            f.severity in BLOCKING_SEVERITIES for f in result.new_findings
        )
        result.recommendation, meaning = converged_recommendation(
            result.recommendation, profile, has_blocking=has_blocking
        )
        rendered = render_followup(
            result,
            pr.head_sha,
            previous_sha,
            profile,
            diff_paths=set(pr.paths),
            ranges=commentable(diff),
        )
        team = ctx.trusted_input
        hints = ActionHints(
            author_is_team=team, recommendation=meaning, changed_paths=pr.paths
        )
        # A follow-up someone asked for drafts for them under a key of its own, as a
        # requested review does: under the commit's key alone it was taken for the
        # follow-up a scan recorded at that commit, and dropped with its draft.
        asked = f"req:{event.id}" if request is not None and request.manual else ""
        followup_action = make_action(
            ActionKind.REVIEW_POST,
            pr.repo,
            ReviewPostPayload(
                body=rendered.body,
                comments=rendered.comments,
                recommendation=result.recommendation,
                runtime=answer.runtime,
                kind="followup",
                # The last reviewed commit, so a revised follow-up renders the same.
                result={
                    **result.model_dump(mode="json"),
                    "previous_sha": previous_sha,
                },
            ),
            number=pr.number,
            head_sha=pr.head_sha,
            discriminator=asked,
            rationale=f"follow-up since {short_sha(previous_sha)}",
            hints=hints,
            draft_for=request.by if request else None,
        )
        schedule_pretranslate_action(
            ctx, followup_action, profile, requested_by=request.by if request else None
        )
        actions = [followup_action]
        for status in result.statuses:
            if status.status != "resolved":
                continue
            target = self._thread_for(ctx, pr, status.id)
            if target is not None:
                thread, first = target
                actions.append(
                    make_action(
                        ActionKind.THREAD_REPLY,
                        pr.repo,
                        ThreadReplyPayload(
                            comment_id=first.id,
                            body=f"Resolved in `{short_sha(status.fixed_in or pr.head_sha)}`.",
                            path=thread.path,
                            line=thread.line,
                            author=first.author or None,
                            excerpt=comment_excerpt(first.body) or None,
                            url=comment_url(pr, first.id) or None,
                        ),
                        number=pr.number,
                        head_sha=pr.head_sha,
                        discriminator=status.id,
                        hints=hints,
                        draft_for=request.by if request else None,
                    )
                )
        if meaning == "ready":
            actions.append(
                make_action(
                    ActionKind.LABEL_APPLY,
                    pr.repo,
                    LabelPayload(remove_roles=["changes_requested"]),
                    number=pr.number,
                    head_sha=pr.head_sha,
                    discriminator=f"{asked}:followup" if asked else "followup",
                    hints=hints,
                    draft_for=request.by if request else None,
                )
            )
        if result.labels:
            actions.append(
                make_action(
                    ActionKind.LABEL_APPLY,
                    pr.repo,
                    LabelPayload(labels=result.labels),
                    number=pr.number,
                    head_sha=pr.head_sha,
                    discriminator=f"{asked}:followup:labels"
                    if asked
                    else "followup:labels",
                    rationale=f"labels the follow-up suggests: {', '.join(result.labels)}",
                    hints=hints,
                    draft_for=request.by if request else None,
                )
            )
        await supersede_older_reviews(
            ctx, pr.repo, pr.number, pr.head_sha, check_current=True
        )
        repro_events, repro_summary = await resolve_review_reproduction(
            ctx, pr, profile, result.quality
        )
        return PlaybookResult(
            actions=actions,
            events=repro_events,
            result={
                "statuses": len(result.statuses),
                "new": len(result.new_findings),
                "labels": result.labels,
                "followup_scope": followup_scope,
                **(
                    {"delta_files": delta_files, "delta_lines": delta_lines}
                    if delta_files is not None and delta_lines is not None
                    else {}
                ),
                **machine.summary(pr.head_sha),
                **repro_summary,
            },
        )

    async def _choose_scope(
        self,
        ctx: PlaybookContext,
        workdir: Path,
        previous_sha: str | None,
        head_sha: str,
        profile: RepoProfile,
    ) -> tuple[Literal["delta", "blind_full"], int | None, int | None]:
        """Decide whether this follow-up runs a fast focused ``delta`` audit or a
        ``blind_full`` review of the whole PR."""
        mode = profile.review.followup_mode
        if mode == "blind_full" or not previous_sha:
            return "blind_full", None, None
        changed = await ctx.workspace.changed_files(workdir, previous_sha, head_sha)
        if changed is None:
            # Force-push or unreachable prior commit: fall back to blind full review.
            return "blind_full", None, None
        delta_diff = without_generated(
            await ctx.workspace.diff(workdir, previous_sha, head_sha)
        )
        delta_files, delta_lines = delta_diff_stats(delta_diff)
        if mode == "delta":
            return "delta", delta_files, delta_lines
        if (
            delta_files <= FOLLOWUP_DELTA_MAX_FILES
            and delta_lines <= FOLLOWUP_DELTA_MAX_LINES
        ):
            return "delta", delta_files, delta_lines
        return "blind_full", delta_files, delta_lines

    async def _prompt(
        self,
        ctx: PlaybookContext,
        pr: PrSnapshot,
        profile: RepoProfile,
        base_ref: str,
        workdir: Path,
        machine: ReviewMachine,
        *,
        scope: Literal["delta", "blind_full"] = "blind_full",
        previous_sha: str | None = None,
        prior: _PriorFindings | None = None,
        approved: bool = False,
        delta_files: int | None = None,
        delta_lines: int | None = None,
        allow_auto_reproduce: bool = False,
    ) -> str:
        """Stage 1 of a follow-up review.

        - ``blind_full``: a blind, independent full review of the entire PR diff
          against ``origin/{base_ref}`` (unanchored by earlier findings; Stage 2
          reconciles earlier findings).
        - ``delta``: a fast focused follow-up for small incremental pushes, checking
          earlier open findings against ``git diff {previous_sha}..HEAD`` and
          auditing the changed hunks and their touched modules/callers without
          re-reading untouched files across the whole PR.
        """
        extra_blocks: list[str] = []
        if scope == "delta" and previous_sha:
            size_hint = (
                f" ({delta_files} files, {delta_lines} changed lines)"
                if delta_files is not None and delta_lines is not None
                else ""
            )
            if approved and not (prior and prior.text):
                scope_block = (
                    f"This is a focused delta follow-up of a small push since the "
                    f"last approved review at `{short_sha(previous_sha)}`{size_hint}. "
                    f"Inspect `git diff {previous_sha}..HEAD` and the touched modules/"
                    "callers to check whether the new commits introduce any bug, "
                    "regression, or contract violation. Do not re-audit unrelated "
                    "unchanged files across the whole PR from scratch, and do not add "
                    "fresh style nits to unchanged code."
                )
            else:
                scope_block = (
                    f"This is a focused delta follow-up of a small push since the "
                    f"last reviewed commit `{short_sha(previous_sha)}`{size_hint}. "
                    f"Inspect `git diff {previous_sha}..HEAD` (not the entire PR from "
                    "scratch unless a fix reveals a wider design flaw in that module): "
                    "(1) verify each open earlier finding below against the code at "
                    "HEAD and note the fixing commit SHA when resolved, and "
                    "(2) audit every changed hunk and its directly affected callers/"
                    "modules for incomplete fixes, regressions, or newly introduced "
                    "bugs. Skip re-reading unrelated unchanged files and do not pile "
                    "fresh nits onto unchanged areas."
                )
                if prior and prior.text:
                    extra_blocks.append(
                        "Earlier open findings to verify at HEAD:\n"
                        + untrusted("earlier.findings", prior.text, 30_000)
                    )
        else:
            scope_block = (
                f"Perform a fresh, independent full review of the entire PR diff "
                f"(`origin/{base_ref}...HEAD`), not only the latest commits. Audit every "
                "changed area thoroughly from scratch for bugs, regressions, "
                "contract/invariant violations, and design issues without reading or "
                "anchoring on earlier review comments or findings — even if earlier "
                "reviews exist on the PR. Reconciling earlier findings against your "
                "review happens in a separate step after you finish this report."
            )
        if machine.token:
            testing = machine.testing(
                ctx, reproduce=True, allow_auto_reproduce=allow_auto_reproduce
            )
            earlier = await earlier_work(ctx, pr)
            testing = f"{testing}\n\n{earlier}" if earlier else testing
        else:
            testing = NOTHING_RUNS.format(
                note=machine.note or "No test machine is attached to this review."
            )
        return "\n\n".join(
            part
            for part in [
                review_call(profile, ctx.service.skills_dir, workdir, pr, "review"),
                checkout_line(pr.head_sha, base_ref),
                scope_block,
                *extra_blocks,
                review_rules(profile, ctx.requested_by),
                testing,
                testing_block(await reproduction_record(ctx.store, pr.repo, pr.number)),
                review_instructions_block(profile),
                writing_block(profile, own_review_skill(profile, workdir) is not None),
                notes_block(await load_notes(ctx.store, ctx.requested_by), "reviews")
                if ctx.requested_by
                else "",
                work_lessons_block(
                    await ctx.knowledge.agent_lessons(
                        pr.repo, [machine.lab] if machine.lab else []
                    )
                ),
                forge_note(pr),
            ]
            if part
        )

    async def _prior_findings(
        self, ctx: PlaybookContext, pr: PrSnapshot
    ) -> _PriorFindings:
        """Still-open findings from earlier rounds (excluding findings already marked
        ``resolved`` in a later follow-up) and the next unused ``F<n>`` number."""
        records = await ctx.store.list_review_records(pr.repo, pr.number)
        results: list[dict] = [r.result for r in records if isinstance(r.result, dict)]
        if not results:
            # Reviews the service only recorded, oldest first, when none was posted.
            drafts = await ctx.store.list_actions(
                repo=pr.repo,
                number=pr.number,
                kinds=[ActionKind.REVIEW_POST],
                statuses=list(RECORDED),
                limit=20,
            )
            results = [
                res
                for draft in reversed(drafts)
                if isinstance((res := draft.action.payload.get("result")), dict)
            ]

        if results:
            active: dict[str, str] = {}
            severities: dict[str, str] = {}
            unkeyed: list[str] = []
            resolved: set[str] = set()
            max_num = 0

            def _bump(fid: str) -> None:
                nonlocal max_num
                m = _FINDING_ID_RE.match(fid)
                if m:
                    max_num = max(max_num, int(m.group(1)))

            def _fmt(f: dict) -> str:
                fid = str(f.get("id") or "").strip()
                path = f.get("path")
                line = f.get("line")
                loc = (
                    f" ({path}:{line})"
                    if path and line
                    else (f" ({path})" if path else "")
                )
                return f"{fid} [{f.get('severity')}] {f.get('title')}{loc}: {str(f.get('body', ''))[:400]}"

            for res in results:
                for f in res.get("findings") or []:
                    if not isinstance(f, dict):
                        continue
                    fid = str(f.get("id") or "").strip()
                    _bump(fid)
                    line = _fmt(f)
                    if fid:
                        active[fid] = line
                        if f.get("severity"):
                            severities[fid] = str(f["severity"])
                        resolved.discard(fid)
                    else:
                        unkeyed.append(line)
                for s in res.get("statuses") or []:
                    if not isinstance(s, dict):
                        continue
                    sid = str(s.get("id") or "").strip()
                    _bump(sid)
                    status = s.get("status")
                    if status == "resolved" and sid:
                        resolved.add(sid)
                    elif status in ("open", "partial") and sid:
                        resolved.discard(sid)
                        note = str(s.get("note") or "").strip()
                        if sid in active and note:
                            base = active[sid].split(" [last status:", 1)[0]
                            active[sid] = (
                                f"{base} [last status: {status} — {note[:200]}]"
                            )
                for f in res.get("new_findings") or []:
                    if not isinstance(f, dict):
                        continue
                    fid = str(f.get("id") or "").strip()
                    _bump(fid)
                    line = _fmt(f)
                    if fid:
                        active[fid] = line
                        if f.get("severity"):
                            severities[fid] = str(f["severity"])
                        resolved.discard(fid)
                    else:
                        unkeyed.append(line)

            open_lines = [
                line for fid, line in active.items() if fid not in resolved
            ] + list(dict.fromkeys(unkeyed))
            return _PriorFindings(
                text="\n".join(open_lines),
                next_id=max_num + 1,
                structured=True,
                severities=severities,
            )

        ids = {i.lower() for i in ctx.identities()}
        legacy = ctx.require_profile().comments.legacy_markers
        texts = [
            c.body
            for c in pr.comments
            if c.author.lower() in ids
            and any(
                m.kind in ("review", "followup") for m in parse_markers(c.body, legacy)
            )
        ]
        texts += [r.body for r in pr.reviews if r.author.lower() in ids and r.body]
        joined = "\n\n---\n\n".join(texts)
        max_num = max(
            (int(m.group(1)) for m in _MARKER_ID_RE.finditer(joined)),
            default=0,
        )
        return _PriorFindings(
            text=joined, next_id=max_num + 1, structured=False, severities={}
        )

    def _thread_for(
        self, ctx: PlaybookContext, pr: PrSnapshot, finding_id: str
    ) -> tuple[ReviewThread, ThreadComment] | None:
        ids = {i.lower() for i in ctx.identities()}
        for thread in pr.threads:
            if thread.is_resolved or not thread.comments:
                continue
            first = thread.comments[0]
            if first.author.lower() in ids and first.body.startswith(
                f"**{finding_id} ·"
            ):
                already = any(
                    c.author.lower() in ids and "Resolved in" in c.body
                    for c in thread.comments[1:]
                )
                if not already and not same_commit(first.commit_sha, pr.head_sha):
                    return thread, first
        return None
