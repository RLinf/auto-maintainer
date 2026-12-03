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

"""The memory gate (design 2.3): stage memory changes and merge the ones that may merge."""

from __future__ import annotations

import logging

from ..domain.events import Event, EventKind
from ..domain.memory import MemoryChange, MemoryChangeState, Tier, lock_path
from ..domain.records import AuditEntry
from ..profiles.gate import ci_approver_needed, memory_change_ready, owner_needed
from ..profiles.lock import parse_lock
from ..profiles.service import finalize_lock_files
from .context import ExecContext

log = logging.getLogger(__name__)


async def try_merge_memory(x: ExecContext, change: MemoryChange) -> MemoryChange:
    """Stage ``change`` if needed, and merge it when the memory gate allows.

    One change at a time, read again once the lock is held, so a change another
    caller just merged is returned as merged instead of failing to merge twice.
    """
    async with x.memory_lock:
        fresh = await x.store.get_memory_change(change.id)
        return await _try_merge(x, fresh or change)


async def _owner_waits(x: ExecContext, change: MemoryChange) -> str | None:
    """Why ``change`` waits for the service's owner, or ``None``: a change to when a
    repository's reviews start on their own needs their approval beside its
    maintainers' (``profiles.gate.owner_needed``), checked live."""
    needs = []
    for repo in change.repos:
        lock = parse_lock(change.files.get(lock_path(repo)), "memory")
        if lock is not None and owner_needed(
            await x.profiles.active(repo), lock.to_profile()
        ):
            needs.append(repo)
    if not needs:
        return None
    approvers = {login for logins in change.approvals.values() for login in logins}
    if x.is_owner is not None:
        for login in sorted(approvers):
            if await x.is_owner(login):
                return None
    return (
        f"changing when reviews of {', '.join(needs)} start on their own waits for "
        "the service's owner"
    )


async def _ci_approver_waits(x: ExecContext, change: MemoryChange) -> str | None:
    """Why ``change`` waits for the maintainer named in ``ci.start.auto_approve.by``,
    or ``None``: enabling or changing automatic CI approval delegates that person's
    GitHub sign-in, so they must approve the change themselves."""
    for repo in change.repos:
        lock = parse_lock(change.files.get(lock_path(repo)), "memory")
        if lock is None:
            continue
        needed = ci_approver_needed(await x.profiles.active(repo), lock.to_profile())
        if not needed:
            continue
        approvers = {login.lower() for login in change.approvals.get(repo, [])}
        if needed.lower() not in approvers:
            return (
                f"enabling ci.start.auto_approve as {needed} on {repo} waits for "
                f"{needed}'s own approval"
            )
    return None


async def _try_merge(x: ExecContext, change: MemoryChange) -> MemoryChange:
    if change.state != MemoryChangeState.OPEN:
        return change
    if not change.branch:
        change.branch = await x.memory.stage_change(change)
        await x.store.save_memory_change(change)
    remote = x.memory.remote_repo()
    if remote and change.pr_number is None and change.tier != Tier.T0:
        try:
            approvals = (
                ", ".join(f"{r}: {', '.join(v)}" for r, v in change.approvals.items())
                or "none yet"
            )
            body = f"{change.description}\n\nTier: {change.tier}. Repositories: {', '.join(change.repos)}. Approvals: {approvals}."
            ref = await x.writer.create_service_pr(
                remote, change.branch, "main", change.title, body
            )
            change.pr_number = ref.id
            await x.store.save_memory_change(change)
        except Exception as e:  # the dashboard path still works without the PR
            log.warning("could not open a memory PR for %s: %s", change.id, e)

    auto: dict[str, bool] = {}
    notice: dict[str, int] = {}
    for repo in change.repos:
        profile = await x.profiles.active(repo)
        auto[repo] = bool(profile and profile.memory.knowledge_auto_merge)
        notice[repo] = profile.memory.notice_hours if profile else 24
    ready, reason = memory_change_ready(change, auto, notice, x.clock.now())
    if not ready:
        log.info("memory change %s waits: %s", change.id, reason)
        return change
    waits = await _owner_waits(x, change)
    if waits:
        log.info("memory change %s waits: %s", change.id, waits)
        return change
    ci_waits = await _ci_approver_waits(x, change)
    if ci_waits:
        log.info("memory change %s waits: %s", change.id, ci_waits)
        return change

    now = x.clock.now()
    if change.tier == Tier.T2:
        finalized = finalize_lock_files(change, now)
        if finalized.files != change.files:
            change = finalized
            change.branch = await x.memory.stage_change(change)
    try:
        sha = await x.memory.merge_change(change)
    except Exception as e:  # a conflict with a maintainer's edit: theirs wins
        change.state = MemoryChangeState.CONFLICT
        change.rejected_reason = str(e)
        await x.store.save_memory_change(change)
        await x.store.add_audit(
            AuditEntry(
                kind="memory",
                summary=f"conflict merging {change.id}: {e}",
                data={"change": change.id},
            )
        )
        return change
    change.state = MemoryChangeState.MERGED
    change.merged_at = now
    await x.store.save_memory_change(change)
    await x.store.add_audit(
        AuditEntry(
            kind="memory",
            summary=f"merged {change.tier} change: {change.title}",
            data={
                "change": change.id,
                "sha": sha,
                "approvals": change.approvals,
                "reason": reason,
            },
        )
    )
    for repo in change.repos or [None]:
        if repo:
            x.profiles.invalidate(repo)
            if lock_path(repo) in change.files:
                record = await x.store.get_repo(repo)
                if record and not record.active:
                    record.active = True
                    await x.store.save_repo(record)
        await x.bus.publish(
            Event(
                kind=EventKind.MEMORY_CHANGED,
                repo=repo,
                payload={
                    "change": change.id,
                    "sha": sha,
                    "paths": sorted(change.files),
                },
            )
        )
    return change
