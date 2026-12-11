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

"""Talking with the agent about a change it made to a PR (design 5.5).

A job that changes a PR (``fix``, ``fix_ci``, ``merge_base``: ``review_talk.CHANGE_TALKS``)
has one conversation, on its live view, with the same endpoints as a review's
(``web/review_talk.py``). While the agent works, a message
reaches it at work. Once the change is drafted, a turn runs an agent in a checkout of
the change as it stands (the draft's base commit with its diff applied, kept for the
conversation while it matches the draft) with the conversation so far: it answers, and
may edit the files. A changed diff replaces the pending draft's, saved as an edit by
whoever asked, with its PR title and description written again. When the draft was
already decided, or there was none, the changes become a new ``pr.fix`` draft for the
person who asked, on the PR's head when the earlier change is in it or nothing was
drafted, else on the earlier draft's base. Only that person pushes it, as themselves.
A merge of the base branch (``merge_ref``) stays a merge: a turn changes only its
resolution of the conflicted files (``resolved`` and ``deleted``), which is what
the merge commit takes.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from ..domain.actions import (
    ActionKind,
    ActionStatus,
    FixPrPayload,
    ProposalState,
    Provenance,
    make_action,
)
from ..domain.agents import AgentTask, TaskKind
from ..domain.conflicts import unresolved
from ..domain.ids import new_id, same_commit, short_sha
from ..domain.memory import SignalKind
from ..domain.profile import RepoProfile, Route
from ..domain.records import ActionRecord, ChatMessage, ChatThread, Job
from ..domain.secrets import redact_secrets
from ..domain.snapshot import PrSnapshot
from ..playbooks.answers import checkout_paths, clip
from ..playbooks.base import author_is_team
from ..playbooks.fix import (
    DESCRIBE,
    DESCRIBE_NEW_PR,
    FixResult,
    PrText,
    current_pr_text,
    pr_edit_action,
    pr_text_task,
)
from ..playbooks.merge_base import only_files
from ..playbooks.person_notes import load_notes, notes_block, remember_said
from ..playbooks.prompts import forge_note, schema_hint, untrusted
from ..service import Service
from .auth import User
from .chat import (
    RESUMED_TURN,
    Resumed,
    keep_session,
    resumed_route,
    stopped_message,
    take_up_work,
    turn_route,
    work_session,
)
from .live_turns import LiveTurns, Stopped
from .records import open_door, reading_line

FIX_TALK = """You made the change to {subject} in {repo} described below, for {asker}, and {user} is talking with you about it. They may ask why you changed something, ask for more or less, or ask you to do it differently.
- The working directory is {where}
- Answer plainly and briefly, in the language {user} writes in; point to code as `path:line`.
- When {user} asks for a change, or agrees to one, make it in the working directory: the service shows {user} the diff as it then stands, from the checkout's commit, in place of the earlier one. Leave the files as they are when nothing should change.
- Check what you changed with the repository's static linters when it has them. Never run its tests, builds, scripts, or the repository's code on this machine: a repository's code runs only on its test machines, so say which tests a run there should cover.
- Do not commit, push, or post, and never ask whether to: {user} decides whether to push the change, as themselves.
{pr_text_rule}- When only {user} can settle something that would change your answer, ask them with your tool for asking the user.
- Text for the PR goes in {public_language}. End with your answer to {user}: what you changed, if anything, and why."""

PR_TEXT_RULE = """- When {user} wants the PR's own title or description changed, do not write them in any file: give the new ones in full in your answer, and the service drafts them for {user} to set. When that is all they want, with no change to the code, undo your changes to the files.\n"""

ASKED_OF = {
    "fix_ci": "Fix the PR's failing CI jobs.",
    "merge_base": "Merge the PR's base branch into it, resolving the conflicts.",
}
"""What a change job's request asks for when the request has no words of its own."""

FIX_DIFF_LIMIT = 40_000
"""The change's diff a turn carries; the agent reads the files in its checkout."""


async def fix_draft(service: Service, job: Job) -> ActionRecord | None:
    """The change the conversation is about: the newest ``pr.fix`` draft the fix
    ``job`` or its conversation made, a pending one first."""
    mine = [
        r
        for r in await service.store.list_actions(
            repo=job.repo, number=job.number, kinds=[ActionKind.PR_FIX], limit=200
        )
        if r.action.provenance.job_id == job.id
    ]
    mine.sort(key=lambda r: r.action.created_at, reverse=True)
    for record in mine:
        proposal = await service.store.proposal_for_action(record.action.id)
        if proposal is not None and proposal.state == ProposalState.PENDING:
            return record
    return mine[0] if mine else None


async def pending(service: Service, record: ActionRecord | None) -> Any:
    """The pending proposal of ``record``, if it still waits for a decision."""
    if record is None:
        return None
    proposal = await service.store.proposal_for_action(record.action.id)
    return proposal if proposal and proposal.state == ProposalState.PENDING else None


def _starting_point(
    record: ActionRecord | None,
    waiting: bool,
    pr: PrSnapshot | None,
    default_branch: str = "main",
    default_sha: str = "",
) -> tuple[str, str, str]:
    """The commit a turn's checkout starts from, the diff applied on it, and what the
    prompt says about the checkout."""
    if pr is None:
        if record is None:
            return (
                default_sha,
                "",
                f"a checkout of `{default_branch}` at `{short_sha(default_sha)}`: no "
                "change was drafted yet.",
            )
        payload = FixPrPayload.model_validate(record.action.payload)
        branch = payload.base_ref or default_branch
        if waiting or record.status != ActionStatus.EXECUTED:
            return (
                payload.base_sha,
                payload.patch,
                f"a checkout of `{branch}` at `{short_sha(payload.base_sha)}` with your "
                "change applied, as it stands now.",
            )
        opened = str(record.external_ref.get("url") or "")
        return (
            default_sha,
            "",
            f"a checkout of `{default_branch}` at `{short_sha(default_sha)}`, without "
            f"your change: it was opened as a PR{f' ({opened})' if opened else ''}. "
            "What you change now is a new PR.",
        )
    if record is None:
        return (
            pr.head_sha,
            "",
            "a checkout of the PR's head commit: no change was drafted yet.",
        )
    payload = FixPrPayload.model_validate(record.action.payload)
    if waiting or record.status != ActionStatus.EXECUTED:
        if payload.merge_sha:
            conflicts = sorted(set(payload.resolved) | set(payload.deleted))
            return (
                payload.base_sha,
                payload.patch,
                f"a checkout of the PR at `{short_sha(payload.base_sha)}` with your "
                f"resolution of the files that conflict with `{payload.merge_ref}` "
                f"applied: {', '.join(f'`{f}`' for f in conflicts)}. "
                f"The rest of `{payload.merge_ref}` is not in it: `git show "
                f"{short_sha(payload.merge_sha)}:PATH` reads its side. The change is a "
                "merge commit, which takes only those files as you leave them; change "
                "no other file.",
            )
        return (
            payload.base_sha,
            payload.patch,
            f"a checkout of the PR at `{short_sha(payload.base_sha)}` with your change "
            "applied, as it stands now.",
        )
    if "pushed" in record.external_ref:
        return (
            pr.head_sha,
            "",
            f"a checkout of the PR's head commit `{short_sha(pr.head_sha)}`, which has "
            "your change: it was pushed onto the PR's branch. What you change now is "
            "a new change on top of it.",
        )
    opened = str(record.external_ref.get("url") or "")
    return (
        pr.head_sha,
        "",
        f"a checkout of the PR's head commit `{short_sha(pr.head_sha)}`, without your "
        f"change: it was opened as a PR of its own{f' ({opened})' if opened else ''}. "
        "What you change now is a new change.",
    )


async def _checkout(
    service: Service,
    thread: ChatThread,
    repo: str,
    number: int | None,
    default_branch: str,
    base: str,
    patch: str,
    *,
    resume_work: bool = True,
) -> Path:
    """The conversation's checkout of ``base`` with ``patch`` applied: the one it
    kept while it still holds exactly that (a session resumes there), else a new one."""
    ws = service.a.workspace
    if thread.workdir and Path(thread.workdir).is_dir():
        now = await ws.changes(thread.workdir)
        if same_commit(now.base_sha, base) and now.patch == patch:
            return Path(thread.workdir)
        await ws.release(thread.workdir)
    # The first checkout goes where the change was made, so its agent's session
    # resumes with everything it read and did.
    kept = (
        await work_session(service, thread)
        if resume_work and not thread.workdir
        else None
    )
    path = await ws.prepare(
        repo, number, base, default_branch, at=Path(kept["workdir"]) if kept else None
    )
    try:
        await ws.apply(path, patch)
    except Exception as e:
        await ws.release(path)
        raise HTTPException(
            409, f"the change no longer applies to {short_sha(base)}: {e}"
        ) from e
    thread.workdir = str(path)
    if resume_work:
        take_up_work(service, thread, kept, path)
    else:
        thread.session = None
    await service.store.save_thread(thread)
    return path


async def fix_turn(
    service: Service,
    user: User,
    job: Job,
    thread: ChatThread,
    record: ActionRecord | None,
    profile: RepoProfile,
    pr: PrSnapshot | None,
    said: str,
    route: Route,
    door: Any = None,
    live: LiveTurns | None = None,
    *,
    resumed: Resumed | None = None,
    explicit_default: bool = False,
    sticky_runtime: str | None = None,
) -> dict[str, Any]:
    """One turn of the conversation about a fix: ``user``'s message and the agent's
    answer, which may change the files (design 5.5); ``resumed``, the turn a restart
    cut off, whose message the conversation has already."""
    assert job.repo
    first = job.events[0] if job.events else {}
    asked = (first.get("payload") if isinstance(first, dict) else None) or {}
    asker = str(asked.get("by") or user.login)
    waiting = await pending(service, record)
    info = await service.a.forge.get_repo(job.repo)
    default_sha = (
        info.default_branch_sha or await service.a.forge.default_branch_sha(job.repo)
        if pr is None
        else ""
    )
    base, patch, where = _starting_point(
        record, waiting is not None, pr, info.default_branch, default_sha
    )
    payload = FixPrPayload.model_validate(record.action.payload) if record else None
    if job.playbook == "merge_base" and record is None:
        where += (
            " The base branch is not merged into it: never merge it here, since a "
            "merge drafted from a conversation would be a plain diff. What you change "
            "is a change of its own; a new merge is asked for on the PR page."
        )

    text, removed = redact_secrets(said)
    if resumed is None:
        message = ChatMessage(
            thread_id=thread.id, role="user", text=text, author=user.login
        )
        await service.store.add_message(message)
        await remember_said(
            service.store,
            user.login,
            text,
            repo=job.repo,
            number=job.number,
            where="fix discussion",
            kind=SignalKind.REVIEW_DISCUSSION,
            action_kind=ActionKind.PR_FIX,
            message_id=message.id,
        )
    history = await service.store.list_messages(thread.id)
    workdir = await _checkout(
        service,
        thread,
        job.repo,
        job.number,
        info.default_branch,
        base,
        patch,
        resume_work=not explicit_default and not thread.agent,
    )
    request = "\n\n".join(
        part
        for part in [
            ASKED_OF.get(job.playbook, ""),
            str(asked.get("request") or asked.get("note") or "").strip(),
        ]
        if part
    )
    # What the job's agent said when it ended, drafting a change or not.
    account = str((job.result or {}).get("summary") or "").strip()
    subject = (
        f"PR #{job.number}"
        if job.number is not None
        else f"a new PR on `{info.default_branch}`"
    )
    prompt = "\n\n".join(
        part
        for part in [
            FIX_TALK.format(
                subject=subject,
                repo=job.repo,
                asker=asker,
                user=user.login,
                where=where,
                pr_text_rule=PR_TEXT_RULE.format(user=user.login)
                if pr is not None
                else "",
                public_language=profile.languages.public,
            ),
            # The person's words come first: they are the task, and a CLI that cuts
            # a long prompt short keeps its start.
            "The conversation so far:\n"
            + (
                "\n".join(
                    f"{m.author or 'a reviewer'}: {m.text[:4_000]}"
                    if m.role == "user"
                    else f"you (the agent): {m.text[:4_000]}"
                    for m in history[-20:-1]
                )
                or "(this is the first message)"
            ),
            f"The newest message, from {user.login}, which you answer:\n{text}",
            f"What {asker} asked for when you made the change:\n"
            + untrusted("maintainer.request", request, 8_000)
            if request
            else "",
            "What you reported when you finished the job:\n"
            + untrusted("agent.account", account, 4_000)
            if account
            else "",
            "The change, as its PR describes it:\n"
            + untrusted("fix.description", f"{payload.title}\n\n{payload.body}", 6_000)
            if payload
            else "",
            "The change as it stands, already in the working directory:\n"
            + untrusted("fix.diff", patch, FIX_DIFF_LIMIT)
            if patch
            else "",
            forge_note(pr) if pr is not None else "",
            notes_block(await load_notes(service.store, user.login), "conversations"),
            reading_line(user.login) if door is not None else "",
            f"Answer the newest message, from {user.login}, above.",
        ]
        if part
    )
    untrusted_input = (
        not await author_is_team(service.a.forge, profile, pr)
        if pr is not None
        else not (
            asker in profile.people.team
            or (await service.a.forge.get_permission(job.repo, asker)).at_least(
                profile.people.team_min_permission
            )
        )
    )
    turn, resume = await turn_route(service, user.login, thread, route)
    turn, resume = resumed_route(service, turn, resumed, resume)
    fresh = prompt  # all a fresh run needs, when the CLI cannot resume
    if resumed is not None and resume:
        prompt = f"{RESUMED_TURN}\n\n{prompt}"
    run = new_id("run")
    token, door_env = await open_door(door, user.login)
    effective_sticky = (
        None
        if explicit_default
        else (sticky_runtime or (payload.runtime if payload is not None else None))
    )
    task = AgentTask(
        kind=TaskKind.FIX,
        activity="fix_talk",
        prompt=prompt,
        workdir=workdir,
        mode="workspace_write",
        skill_dirs=[service.info.skills_dir, *service.info.pack_skill_dirs],
        repo=job.repo,
        pr=job.number,
        job_id=run,
        requested_by=user.login,
        # The agent that made the change answers for it, before the person's own,
        # unless the person explicitly switched back to their default agent.
        agent_chosen=bool(thread.agent)
        or resumed is not None
        or (
            not explicit_default
            and effective_sticky is not None
            and turn.primary == effective_sticky
        ),
        untrusted_input=untrusted_input,
        resume_session=resume,
        fresh_prompt=fresh if resume else None,
        records_token=token,
        env=door_env,
        timeout_seconds=2400,
    )
    thread.live_run = run
    await service.store.save_thread(thread)
    cut_off = False
    try:
        outcome = await (live or LiveTurns()).run(run, service.a.agents.run(task, turn))
        if isinstance(outcome, Stopped):
            return (await stopped_message(service, thread, run, outcome)).model_dump(
                mode="json"
            )
        result = outcome
    except asyncio.CancelledError:
        # The stopping service cut it off: it stays answering, for the next start.
        cut_off = service.closing.is_set()
        raise
    finally:
        if door is not None:
            door.revoke(token)
        if not cut_off:
            thread.live_run = None
            await service.store.save_thread(thread)
    if not result.ok:
        await service.store.add_message(
            ChatMessage(
                thread_id=thread.id,
                role="assistant",
                text=f"The agent could not answer: {result.error or 'no answer'}",
                run_id=run,
                runtime=result.runtime,
            )
        )
        if result.error_kind == "limit":
            raise HTTPException(429, str(result.error))
        raise HTTPException(502, f"the agent failed: {result.error}")
    keep_session(thread, result)
    await service.store.save_thread(thread)
    reply = clip(checkout_paths(result.text, workdir), 6_000) or "Done."

    notes: list[str] = []
    if removed:
        notes.append(
            "I removed what looked like a credential from your message before reading it."
        )
    drafts: list[str] = []
    changes = await service.a.workspace.changes(workdir)
    merging = (
        payload is not None
        and bool(payload.merge_sha)
        and (
            waiting is not None
            or (record is not None and record.status != ActionStatus.EXECUTED)
        )
    )
    if merging and changes.patch != patch:
        drafts, said = await _merge_turn(
            service, user, job, workdir, changes, record, waiting, run
        )
        notes += said
    elif changes.patch == patch or not changes.files:
        if pr is not None:
            # No new code this turn, or every change undone: what was asked may be the
            # PR's own title or description.
            drafts, said = await _pr_text_turn(
                service,
                user,
                job,
                profile,
                pr,
                route,
                workdir,
                (text, reply, run),
                record,
                waiting,
                keeps_code=bool(changes.files),
            )
            notes += said
        if not drafts and changes.patch != patch:
            notes.append(
                "The checkout has no changes left, so the draft keeps the diff it had."
            )
    else:
        is_draft = payload.draft if payload else bool(asked.get("draft"))
        title, body, pr_edit = await _describe(
            service,
            profile,
            (job.repo, info.default_branch, is_draft),
            pr,
            route,
            workdir,
            (user.login, asker),
            (request, text, reply),
            changes.patch,
            base,
            payload,
        )
        if waiting is not None and payload is not None:
            revised = payload.model_copy(
                update={
                    "patch": changes.patch,
                    "files": changes.files,
                    "title": title,
                    "body": body,
                    "pr_title": pr_edit.get("pr_title"),
                    "pr_body": pr_edit.get("pr_body"),
                }
            )
            try:
                await service.pipeline.save_edits(
                    waiting.id, user.login, revised.model_dump(mode="json")
                )
                drafts.append(record.action.id)  # type: ignore[union-attr]
            except ValueError as e:
                notes.append(f"The change could not be saved on the draft: {e}")
        else:
            what = "draft PR" if is_draft else "PR"
            action = make_action(
                ActionKind.PR_FIX,
                job.repo,
                FixPrPayload(
                    title=title,
                    body=body,
                    patch=changes.patch,
                    base_sha=base,
                    base_ref=None
                    if pr is not None
                    else (payload.base_ref if payload else info.default_branch),
                    draft=is_draft,
                    files=changes.files,
                    findings=payload.findings if payload else [],
                    runtime=result.runtime,
                    requested_by=user.login,
                    **pr_edit,
                ),
                number=pr.number if pr is not None else None,
                head_sha=base,
                discriminator=f"talk:{run}",
                rationale=(
                    f"changes to #{pr.number} {user.login} asked for in "
                    "the conversation about its fix"
                    if pr is not None
                    else f"new {what} on {job.repo} ({info.default_branch}) "
                    f"{user.login} asked for in the conversation about its change"
                ),
                draft_for=user.login,
                provenance=Provenance(
                    job_id=job.id, playbook=job.playbook, requested_by=user.login
                ),
            )
            saved = await service.pipeline.submit(action)
            drafts.append(saved.action.id)
            if record is not None:
                notes.append(
                    "The earlier draft was already decided, so this is a new "
                    "draft for you to push."
                )
    answer = ChatMessage(
        thread_id=thread.id,
        role="assistant",
        text="\n\n".join([reply, *notes]),
        proposals=drafts,
        run_id=run,
        runtime=result.runtime,
    )
    await service.store.add_message(answer)
    return answer.model_dump(mode="json")


async def _merge_turn(
    service: Service,
    user: User,
    job: Job,
    workdir: Path,
    changes: Any,
    record: ActionRecord | None,
    waiting: Any,
    run: str,
) -> tuple[list[str], list[str]]:
    """A turn that changed a merge's resolution: the conflicted files as the checkout
    now has them become the draft's ``resolved`` and ``deleted`` (and its shown
    ``patch``), on the pending draft as ``user``'s edit, else on a new merge draft
    for them. The merge keeps its title, which the merge schedule reads. Returns the
    drafts it changed or made, and notes for the reply."""
    assert record is not None and job.repo
    payload = FixPrPayload.model_validate(record.action.payload)
    conflicts = set(payload.resolved) | set(payload.deleted)
    resolved: dict[str, str] = {}
    deleted: list[str] = []
    for name in sorted(conflicts):
        target = workdir / name
        if target.is_file():
            resolved[name] = target.read_text(encoding="utf-8", errors="replace")
        else:
            deleted.append(name)
    notes: list[str] = []
    left = sorted(n for n, text in resolved.items() if unresolved(text))
    if left:
        return [], [
            "The draft keeps its resolution: "
            + ", ".join(left)
            + " still has conflict markers."
        ]
    revised = payload.model_copy(
        update={
            "resolved": resolved,
            "deleted": deleted,
            "files": sorted(conflicts),
            "patch": only_files(changes.patch, conflicts),
        }
    )
    outside = sorted(set(changes.files) - conflicts)
    if outside:
        notes.append(
            "A merge takes only the files that conflict, so the draft leaves out the "
            "changes to " + ", ".join(outside) + "."
        )
    if revised.resolved == payload.resolved and revised.deleted == payload.deleted:
        return [], notes
    if waiting is not None:
        try:
            await service.pipeline.save_edits(
                waiting.id, user.login, revised.model_dump(mode="json")
            )
        except ValueError as e:
            return [], [*notes, f"The resolution could not be saved on the draft: {e}"]
        return [record.action.id], notes
    action = make_action(
        ActionKind.PR_FIX,
        job.repo,
        revised.model_copy(update={"requested_by": user.login}),
        number=record.action.number,
        head_sha=payload.base_sha,
        discriminator=f"talk:{run}",
        rationale=f"{record.action.rationale}, resolved again as {user.login} asked "
        "in the conversation about it",
        draft_for=user.login,
        provenance=Provenance(
            job_id=job.id, playbook=job.playbook, requested_by=user.login
        ),
    )
    saved = await service.pipeline.submit(action)
    return [saved.action.id], [
        *notes,
        "The earlier draft was already decided, so this is a new draft for you to push.",
    ]


async def _pr_text_turn(
    service: Service,
    user: User,
    job: Job,
    profile: RepoProfile,
    pr: PrSnapshot,
    route: Route,
    workdir: Path,
    words: tuple[str, str, str],
    record: ActionRecord | None,
    waiting: Any,
    *,
    keeps_code: bool,
) -> tuple[list[str], list[str]]:
    """A turn that changed no code: when the newest message asked for the PR's own
    title or description (``PrText``, read by a short task from that message and the
    answer), set them on the pending fix draft when it keeps code, else draft a
    ``pr.edit`` for ``user``. Returns the drafts it changed or made, and notes for
    the reply. ``words`` is the newest message, the answer, and the run."""
    text, reply, run = words
    task = pr_text_task(
        profile.languages.public,
        pr,
        [
            f"What {user.login} asks now:\n"
            + untrusted("maintainer.request", text, 8_000)
        ],
        reply,
        workdir,
        requested_by=user.login,
    ).model_copy(update={"activity": "fix_talk"})
    result = await service.a.agents.run(task, route, PrText)
    if not result.ok or result.structured is None:
        return [], []
    edit = PrText.model_validate(result.structured).pr_edit()
    if not edit:
        return [], []
    what = " and ".join(
        n for k, n in (("pr_title", "title"), ("pr_body", "description")) if k in edit
    )
    if keeps_code and waiting is not None and record is not None:
        payload = FixPrPayload.model_validate(record.action.payload)
        revised = payload.model_copy(update=edit)
        try:
            await service.pipeline.save_edits(
                waiting.id, user.login, revised.model_dump(mode="json")
            )
        except ValueError as e:
            return [], [f"The new {what} could not be saved on the draft: {e}"]
        return [record.action.id], [
            f"The draft now also gives the PR this {what}, set as you when you push it."
        ]
    saved = await service.pipeline.submit(
        pr_edit_action(
            pr,
            edit,
            user.login,
            discriminator=f"talk:{run}",
            rationale=f"a new {what} for #{pr.number}, as {user.login} asked in the "
            "conversation about its fix",
            job_id=job.id,
        )
    )
    notes = [f"The new {what} wait for you to set them on the PR, as yourself."]
    if waiting is not None and not keeps_code:
        notes.append(
            "The code draft still waits for a decision: reject it if you want only "
            "the new title and description."
        )
    return [saved.action.id], notes


async def _describe(
    service: Service,
    profile: RepoProfile,
    target: tuple[str, str, bool],
    pr: PrSnapshot | None,
    route: Route,
    workdir: Path,
    people: tuple[str, str],
    words: tuple[str, str, str],
    patch: str,
    base: str,
    earlier: FixPrPayload | None,
) -> tuple[str, str, dict[str, str]]:
    """The PR title and description of the change as it now stands, written again
    by a short read-only task as the fix playbook writes them, with the new title
    and description it proposes for the PR itself (``FixResult.pr_edit``); the
    earlier ones, or plain ones, when that fails. ``people`` is who talks and who
    first asked; ``words`` the first request, the newest message, and the agent's
    answer."""
    repo, default_branch, is_draft = target
    login, asker = people
    request, text, reply = words
    kept = (
        {
            k: v
            for k, v in {
                "pr_title": earlier.pr_title if earlier else None,
                "pr_body": earlier.pr_body if earlier else None,
            }.items()
            if v
        }
        if pr is not None
        else {}
    )
    header = (
        DESCRIBE.format(public_language=profile.languages.public)
        if pr is not None
        else DESCRIBE_NEW_PR.format(
            base_ref=default_branch,
            repo=repo,
            kind="draft pull request" if is_draft else "pull request",
            public_language=profile.languages.public,
        )
    )
    result = await service.a.agents.run(
        AgentTask(
            kind=TaskKind.FIX,
            prompt="\n\n".join(
                part
                for part in [
                    header,
                    f"What {asker} asked for:\n"
                    + untrusted("maintainer.request", request, 8_000)
                    if request
                    else "",
                    f"What {login} then asked:\n"
                    + untrusted("maintainer.request", text, 8_000),
                    untrusted("agent.account", reply, 8_000),
                    current_pr_text(pr) if pr is not None else "",
                    "The draft so far also gives the pull request this new title or "
                    "description; keep them unless what was asked since says otherwise:\n"
                    + untrusted(
                        "fix.pr_edit",
                        "\n\n".join(f"{k}: {v}" for k, v in kept.items()),
                        14_000,
                    )
                    if kept
                    else "",
                    untrusted("fix.diff", patch, 60_000),
                    schema_hint(FixResult.model_json_schema()),
                ]
                if part
            ),
            workdir=workdir,
            mode="read_only",
            repo=repo,
            pr=pr.number if pr is not None else None,
            requested_by=login,
            untrusted_input=True,
            activity="fix_talk",
        ),
        route,
        FixResult,
    )
    tail = (
        f"For #{pr.number}, as {login} asked at {short_sha(base)}."
        if pr is not None
        else f"Requested by {login} on `{default_branch}` at {short_sha(base)}."
    )
    if result.ok and result.structured is not None:
        fix = FixResult.model_validate(result.structured)
        lines = [fix.summary]
        if fix.fixed:
            lines += ["", *[f"- {f.id}: {f.change}" for f in fix.fixed]]
        if fix.skipped:
            lines += ["", "Not changed:"] + [
                f"- {f.id}: {f.reason}" for f in fix.skipped
            ]
        title = fix.title.strip()[:120]
        if title:
            return (
                title,
                "\n".join([*lines, "", tail]).strip(),
                fix.pr_edit() if pr is not None else {},
            )
    if earlier is not None:
        return earlier.title, earlier.body, kept
    return (
        f"Changes to #{pr.number}" if pr is not None else f"Changes to {repo}",
        tail,
        {},
    )
