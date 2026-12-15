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

"""The poller (design 5.3): the source of truth for forge state.

It compares fresh snapshots with stored ones and emits an event for each
difference, so a missed webhook costs latency, not correctness.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable

from ..domain.branch_ci import (
    BranchCiSnapshot,
    RecentMergedPr,
    branch_ci_state_key,
    branch_failing_checks,
    evaluate_branch_checks,
)
from ..domain.clock import Clock
from ..domain.codeowners import CODEOWNERS_LOCATIONS
from ..domain.dispatch import is_bot_login
from ..domain.events import Event, EventKind, parse_commands
from ..domain.issue_tasks import (
    comment_triage_key,
    comment_version_stamp,
    load_comment_triages,
    load_resolved_comments,
    parse_tracking_issue,
    resolved_comments_key,
)
from ..domain.issues import is_tracking_issue
from ..domain.markers import parse_markers
from ..domain.ports import EventSink, ForgeReader, Store
from ..domain.profile import RepoProfile
from ..domain.records import PrAssignee
from ..domain.snapshot import (
    CheckStatus,
    IssueSnapshot,
    PrSnapshot,
    PrState,
    ReviewEventState,
)
from ..profiles.loader import IN_REPO_PATH
from ..profiles.service import ProfileService

log = logging.getLogger(__name__)

WATCHED_FILES = (
    IN_REPO_PATH,
    "CONTRIBUTING.md",
    ".github/CONTRIBUTING.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    *CODEOWNERS_LOCATIONS,
)


def diff_snapshots(
    old: PrSnapshot | None, new: PrSnapshot, service_login: str, prefix: str
) -> list[Event]:
    """Events that turn ``old`` into ``new``."""
    base = {
        "repo": new.repo,
        "number": new.number,
        "sha": new.head_sha,
        "source": "poller",
    }
    if old is None or old.state != PrState.OPEN:
        if new.state == PrState.OPEN:
            return [Event(kind=EventKind.PR_OPENED, **base)]
        return []
    events: list[Event] = []
    if new.state != PrState.OPEN:
        return [
            Event(
                kind=EventKind.PR_CLOSED,
                payload={"merged": new.state == PrState.MERGED},
                **base,
            )
        ]
    if new.head_sha != old.head_sha:
        events.append(
            Event(
                kind=EventKind.PR_SYNCHRONIZED, payload={"before": old.head_sha}, **base
            )
        )
    old_unresolved = sum(1 for t in old.threads if not t.is_resolved)
    new_unresolved = sum(1 for t in new.threads if not t.is_resolved)
    threads_changed = new_unresolved != old_unresolved
    mergeable_changed = new.mergeable != old.mergeable
    decision_changed = new.review_decision != old.review_decision
    if (
        (new.title, new.body, new.is_draft) != (old.title, old.body, old.is_draft)
        or threads_changed
        or mergeable_changed
        or decision_changed
    ):
        payload: dict[str, object] = {"draft_changed": new.is_draft != old.is_draft}
        if threads_changed:
            payload["threads_changed"] = True
        if mergeable_changed:
            payload["mergeable_changed"] = True
        if decision_changed:
            payload["decision_changed"] = True
        events.append(
            Event(
                kind=EventKind.PR_UPDATED,
                payload=payload,
                **base,
            )
        )
    added = sorted(set(new.labels) - set(old.labels))
    removed = sorted(set(old.labels) - set(new.labels))
    if added or removed:
        events.append(
            Event(
                kind=EventKind.PR_LABELED,
                payload={"added": added, "removed": removed},
                **base,
            )
        )
    seen_reviews = {r.id for r in old.reviews}
    for review in new.reviews:
        if review.id in seen_reviews:
            continue
        # The service never approves PRs (hard limit); when it runs under a human
        # owner's account, only skip automated reviews (markers or bot accounts) so
        # the owner's own approvals and manual reviews still emit events.
        if (
            review.author.lower() == service_login.lower()
            and review.state != ReviewEventState.APPROVED
            and (
                is_bot_login(service_login)
                or any(m.kind for m in parse_markers(review.body))
            )
        ):
            continue
        events.append(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                payload={
                    "review_id": review.id,
                    "author": review.author,
                    "state": review.state,
                },
                **base,
            )
        )
    seen_comments = {c.id for c in old.comments}
    for comment in new.comments:
        if (
            comment.id in seen_comments
            or comment.author.lower() == service_login.lower()
        ):
            continue
        if any(m.kind for m in parse_markers(comment.body)):
            continue
        commands = [c.model_dump() for c in parse_commands(comment.body, prefix)]
        events.append(
            Event(
                kind=EventKind.PR_COMMENT,
                payload={
                    "comment_id": comment.id,
                    "author": comment.author,
                    "commands": commands,
                },
                **base,
            )
        )
    before = {c.id: c for c in old.checks} if old.head_sha == new.head_sha else {}
    completed = [
        c
        for c in new.checks
        if c.status == CheckStatus.COMPLETED
        and (
            c.id not in before
            or before[c.id].status != CheckStatus.COMPLETED
            or before[c.id].conclusion != c.conclusion
        )
    ]
    if completed:
        events.append(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                payload={
                    "completed": [c.id for c in completed],
                    "failed": [c.id for c in completed if c.failed],
                },
                **base,
            )
        )
    updated_active = [
        c
        for c in new.checks
        if c.status != CheckStatus.COMPLETED
        and (
            c.id not in before
            or before[c.id].status != c.status
            or before[c.id].conclusion != c.conclusion
        )
    ]
    if updated_active:
        events.append(
            Event(
                kind=EventKind.CHECKS_UPDATED,
                payload={
                    "held": [c.id for c in updated_active if c.awaiting_approval],
                    "queued": [
                        c.id
                        for c in updated_active
                        if not c.awaiting_approval and c.status == CheckStatus.QUEUED
                    ],
                    "running": [
                        c.id
                        for c in updated_active
                        if c.status == CheckStatus.IN_PROGRESS
                    ],
                },
                **base,
            )
        )
    return events


FORGE_ROLES = "forge_roles:{repo}#{number}"
"""The roles last copied from the forge for a PR (``sync_roles``), as ``role:login``."""


def forge_name(pr: PrSnapshot) -> str:
    """What the dashboard calls the forge ``pr`` is on."""
    return "GitLab" if "/-/merge_requests/" in pr.url else "GitHub"


async def sync_roles(store: Store, pr: PrSnapshot) -> bool:
    """Copy the roles people gave on the forge itself into ``pr``'s roles here: a
    review request a person made (``requested_directly``, not one the forge made for
    a code owner) makes a reviewer, an assignee an owner; the PR's author takes
    neither. Only what changed on the forge since the last copy is copied, so a role
    someone removed here is not given back while the forge still lists it. A role
    from the forge goes when the forge withdraws it, unless the person reviewed (a
    review ends GitHub's request; their role stays). Roles given here are never
    touched. Returns whether any role changed."""
    author = pr.author.lower()
    wanted = {
        f"{role}:{login.lower()}": (role, login)
        for role, logins in (
            ("reviewer", pr.requested_directly),
            ("owner", pr.assignees),
        )
        for login in logins
        if login.lower() != author and not is_bot_login(login)
    }
    key = FORGE_ROLES.format(repo=pr.repo, number=pr.number)
    before = set(await store.get_state(key) or [])
    held = {
        f"{a.role}:{a.login.lower()}": a
        for a in await store.list_assignees(pr.repo, pr.number)
    }
    stale_bots = [
        a for a in held.values() if a.kind == "forge" and is_bot_login(a.login)
    ]
    if before == set(wanted) and not stale_bots:
        return False
    reviewed = {r.author.lower() for r in pr.reviews} | {
        c.author.lower() for t in pr.threads for c in t.comments
    }
    changed = False
    for a in stale_bots:
        await store.remove_assignee(pr.repo, pr.number, a.login, a.role)
        changed = True
    for entry in set(wanted) - before:
        if entry in held:
            continue
        role, login = wanted[entry]
        await store.add_assignee(
            PrAssignee(
                repo=pr.repo,
                number=pr.number,
                login=login,
                role=role,  # type: ignore[arg-type]
                kind="forge",
                by=forge_name(pr),
            )
        )
        changed = True
    for entry in before - set(wanted):
        role, login = entry.split(":", 1)
        a = held.get(entry)
        if a is None or a.kind != "forge":
            continue
        if role == "reviewer" and login in reviewed and not is_bot_login(a.login):
            continue
        await store.remove_assignee(pr.repo, pr.number, a.login, role)
        changed = True
    await store.set_state(key, sorted(wanted))
    return changed


class Poller:
    def __init__(
        self,
        forge: ForgeReader,
        store: Store,
        bus: EventSink,
        profiles: ProfileService,
        clock: Clock,
        service_login: str,
        serves: Callable[[str], bool] | None = None,
    ) -> None:
        self.serves = serves or (lambda repo: True)
        self.forge = forge
        self.store = store
        self.bus = bus
        self.profiles = profiles
        self.clock = clock
        self.service_login = service_login
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, repo: str) -> asyncio.Lock:
        return self._locks.setdefault(repo, asyncio.Lock())

    async def poll_repo(self, repo: str, reconcile: bool = False) -> list[Event]:
        """Poll one repository; with ``reconcile``, also emit ``pr.reconciled`` for every open PR.

        Polls of one repository run one at a time, whatever started them (the
        schedule, a webhook, a person): two at once would both see a change against
        the same stored snapshot and publish it twice."""
        async with self._lock(repo):
            return await self._poll_repo(repo, reconcile)

    async def _poll_repo(self, repo: str, reconcile: bool) -> list[Event]:
        profile = await self.profiles.active(repo)
        prefix = profile.comments.command_prefix if profile else "/am"
        fresh = {p.number: p for p in await self.forge.list_open_prs(repo)}
        stored = {
            p.number: p for p in await self.store.list_snapshots(repo, open_only=True)
        }
        events: list[Event] = []
        saved = False
        for number, pr in fresh.items():
            old = stored.get(number) or await self.store.get_snapshot(repo, number)
            if old is None or old.fingerprint() != pr.fingerprint():
                events += diff_snapshots(old, pr, self.service_login, prefix)
                await self.store.save_snapshot(pr)
                saved = True
            elif old != pr:
                # Nothing that makes an event changed (a commit's time, a file's
                # counts): keep the fresher record without announcing a change.
                await self.store.save_snapshot(pr)
                saved = True
            if await sync_roles(self.store, pr):
                saved = True
            if reconcile:
                events.append(
                    Event(
                        kind=EventKind.PR_RECONCILED,
                        repo=repo,
                        number=number,
                        sha=pr.head_sha,
                        source="poller",
                    )
                )
        for number, old in stored.items():
            if number in fresh:
                continue
            closed = await self.forge.get_pr(repo, number)
            if closed is None:
                closed = old.model_copy(update={"state": PrState.CLOSED})
            events += diff_snapshots(old, closed, self.service_login, prefix)
            await self.store.save_snapshot(closed)
        record = await self.store.get_repo(repo)
        if record is not None:
            record.last_poll_at = self.clock.now()
            if reconcile:
                record.last_reconcile_at = self.clock.now()
                events += await self._watch_files(repo, record.watched_files)
                record.watched_files = await self._file_hashes(repo)
            await self.store.save_repo(record)
        for event in events:
            await self.bus.publish(event)
        if saved:
            # Dashboards show more than what starts playbooks (a resolved thread, a
            # review asked for): one notice per poll that the repository's PRs changed.
            self._notify_refreshed(repo)
        try:
            await self.poll_issues(repo)
        except Exception as e:
            log.warning("polling issues for %s failed: %s", repo, e)
        try:
            await self.poll_branch_ci(repo, profile=profile)
        except Exception as e:
            log.warning("polling default-branch CI for %s failed: %s", repo, e)
        return events

    async def poll_branch_ci(
        self, repo: str, *, profile: RepoProfile | None = None
    ) -> BranchCiSnapshot | None:
        """Refresh the default branch's latest commit checks for ``repo``, store the
        snapshot, and emit ``branch.checks_failed`` when new real failures appear."""
        if profile is None:
            profile = await self.profiles.active(repo)
        info = await self.forge.get_repo(repo)
        branch = info.default_branch or "main"
        sha = (info.default_branch_sha or "").strip()
        if not sha:
            sha = (await self.forge.default_branch_sha(repo) or "").strip()
        if not sha or sha == "0" * 40:
            return None
        checks = await self.forge.commit_checks(repo, sha)
        state, real_failed, cancelled, running, passed, latest = evaluate_branch_checks(
            checks, profile
        )
        all_snaps = await self.store.list_snapshots(repo, open_only=False)
        merged = [p for p in all_snaps if p.state == PrState.MERGED]
        merged.sort(
            key=lambda p: p.updated_at or p.created_at or self.clock.now(),
            reverse=True,
        )
        recent_merged = [
            RecentMergedPr(
                number=p.number,
                title=p.title,
                author=p.author,
                url=p.url,
                merged_at=p.updated_at,
            )
            for p in merged[:3]
        ]
        snap = BranchCiSnapshot(
            repo=repo,
            branch=branch,
            sha=sha,
            state=state,
            passed=passed,
            running=running,
            failed=real_failed,
            cancelled=cancelled,
            checks=latest,
            recent_merged_prs=recent_merged,
            checked_at=self.clock.now(),
        )
        key = branch_ci_state_key(repo)
        raw_prev = await self.store.get_state(key)
        prev: BranchCiSnapshot | None = None
        if isinstance(raw_prev, dict):
            try:
                prev = BranchCiSnapshot.model_validate(raw_prev)
            except Exception:
                prev = None
        await self.store.set_state(key, snap.model_dump(mode="json"))

        alert_failed = branch_failing_checks(latest, profile)
        if alert_failed:
            prev_ids: set[int] = set()
            if prev is not None and prev.sha == sha:
                prev_ids.update(c.id for c in prev.failed)
                if profile is not None and profile.ci.cancelled_is_failure:
                    prev_ids.update(c.id for c in prev.cancelled)
            cur_ids = {c.id for c in alert_failed}
            if prev is None or prev.sha != sha or not (cur_ids <= prev_ids):
                await self.bus.publish(
                    Event(
                        kind=EventKind.BRANCH_CHECKS_FAILED,
                        repo=repo,
                        sha=sha,
                        payload={
                            "branch": branch,
                            "failed": sorted(cur_ids),
                        },
                        source="poller",
                    )
                )
        return snap

    async def queue_tracking_comment_triage(
        self, old: IssueSnapshot | None, new: IssueSnapshot
    ) -> bool:
        """Publish a background ``issue.comment_triage`` event for newly synced or
        edited unhandled non-maintainer comments on a tracking issue."""
        if not new.comments:
            return False
        old_stamps = (
            {c.id: comment_version_stamp(c) for c in old.comments}
            if old is not None
            else {}
        )
        new_or_edited = [
            c for c in new.comments if old_stamps.get(c.id) != comment_version_stamp(c)
        ]
        if not new_or_edited:
            return False

        maintainers: set[str] = {self.service_login}
        if new.author:
            maintainers.add(new.author)
        profile = await self.profiles.active(new.repo)
        if profile is not None:
            maintainers.update(profile.people.team)
            maintainers.update(profile.people.review_identities)

        resolved = load_resolved_comments(
            await self.store.get_state(resolved_comments_key(new.repo, new.number))
        )
        triages = load_comment_triages(
            await self.store.get_state(comment_triage_key(new.repo, new.number))
        )
        board = parse_tracking_issue(
            new,
            maintainers=maintainers,
            resolved=resolved,
            triages=triages,
            now=self.clock.now(),
        )
        new_ids = {c.id for c in new_or_edited}
        targets = [
            c
            for c in board.comments
            if c.id in new_ids
            and not c.is_maintainer
            and not c.handled
            and not c.resolved
            and c.triage_needs_reply is None
        ]
        if not targets:
            return False
        stamp_by_id = {c.id: comment_version_stamp(c) for c in new.comments}
        sig = ",".join(
            f"{c.id}@{stamp_by_id.get(c.id, '')}"
            for c in sorted(targets, key=lambda x: x.id)
        )
        batch_key = hashlib.sha256(sig.encode()).hexdigest()[:12]
        await self.bus.publish(
            Event(
                kind=EventKind.ISSUE_COMMENT_TRIAGE,
                repo=new.repo,
                number=new.number,
                payload={
                    "comment_ids": [c.id for c in targets],
                    "batch_key": batch_key,
                },
                source="poller",
            )
        )
        return True

    async def poll_issue(self, repo: str, number: int) -> IssueSnapshot | None:
        """Refresh one issue's snapshot from the forge and store it."""
        stored = await self.store.get_issue_snapshot(repo, number)
        fresh = await self.forge.get_issue(repo, number)
        if fresh is None:
            return None
        await self.store.save_issue_snapshot(fresh)
        ev = await self.store.get_issue_evaluation(repo, number)
        tracking = (
            ev is not None and ev.effective_category == "tracking"
        ) or is_tracking_issue(fresh)
        if tracking and (stored is None or fresh != stored):
            await self.queue_tracking_comment_triage(stored, fresh)
        return fresh

    async def poll_issues(self, repo: str) -> list[IssueSnapshot]:
        """Refresh open issues for ``repo`` from the forge, refetching full details
        (comments and linked PRs) for tracking issues or previously-cached issues
        whose comments or body changed, and marking vanished issues closed."""
        fresh = await self.forge.list_open_issues(repo)
        open_numbers: set[int] = set()
        evals = {e.number: e for e in await self.store.list_issue_evaluations(repo)}
        updated: list[IssueSnapshot] = []
        for issue in fresh:
            open_numbers.add(issue.number)
            stored = await self.store.get_issue_snapshot(repo, issue.number)
            ev = evals.get(issue.number)
            tracking = (
                ev is not None and ev.effective_category == "tracking"
            ) or is_tracking_issue(issue)
            changed = (
                stored is None
                or stored.updated_at != issue.updated_at
                or stored.comments_count != issue.comments_count
                or stored.body != issue.body
                or stored.title != issue.title
                or stored.labels != issue.labels
            )
            if not issue.comments:
                needs_full = (
                    tracking
                    and (
                        changed
                        or (
                            stored is not None
                            and issue.comments_count > 0
                            and not stored.comments
                        )
                    )
                ) or (
                    stored is not None
                    and bool(stored.comments)
                    and (
                        stored.comments_count != issue.comments_count
                        or stored.updated_at != issue.updated_at
                    )
                )
                if needs_full:
                    try:
                        full = await self.forge.get_issue(repo, issue.number)
                    except Exception as e:
                        log.warning(
                            "could not fetch full issue %s#%s: %s",
                            repo,
                            issue.number,
                            e,
                        )
                        full = None
                    if full is not None:
                        issue = full
                if stored is not None and not issue.comments:
                    preserved: dict[str, object] = {}
                    if (
                        stored.comments
                        and stored.comments_count == issue.comments_count
                        and stored.updated_at == issue.updated_at
                    ):
                        preserved["comments"] = stored.comments
                    if (
                        stored.linked_prs
                        and not issue.linked_prs
                        and stored.updated_at == issue.updated_at
                    ):
                        preserved["linked_prs"] = stored.linked_prs
                    if preserved:
                        issue = issue.model_copy(update=preserved)
            if stored is None or issue != stored:
                await self.store.save_issue_snapshot(issue)
                if tracking:
                    await self.queue_tracking_comment_triage(stored, issue)
            updated.append(issue)
        await self.store.mark_issues_closed(repo, open_numbers)
        return updated

    def _notify_refreshed(self, repo: str, number: int | None = None) -> None:
        notify = getattr(self.bus, "notify", None)
        if callable(notify):
            notify(
                Event(
                    kind=EventKind.PR_REFRESHED,
                    repo=repo,
                    number=number,
                    source="poller",
                )
            )

    async def poll_pr(self, repo: str, number: int) -> list[Event]:
        """Refresh one PR's snapshot now, as the next poll would, and publish what
        changed; used after the service wrote to it, so the dashboard shows the write
        without waiting for the poll. Waits for a poll of its repository running."""
        async with self._lock(repo):
            return await self._poll_pr(repo, number)

    async def fetch_pr(
        self,
        repo: str,
        number: int,
        *,
        only_existing: bool = False,
        before_publish: Callable[[list[Event]], None] | None = None,
    ) -> PrSnapshot | None:
        """Read ``repo#number`` from the forge under the repository's poll lock,
        update the stored snapshot as ``poll_pr`` does, and return the snapshot.

        With ``only_existing``, snapshots of PRs not yet stored are left for the
        repository poll to discover, so a playbook read never emits ``pr.opened``.
        ``before_publish`` runs before the diff's events are queued on the bus, so a
        caller already acting on the snapshot can avoid waking itself on them."""
        async with self._lock(repo):
            fresh = await self.forge.get_pr(repo, number)
            if fresh is None:
                return None
            await self._record_pr(
                fresh, only_existing=only_existing, before_publish=before_publish
            )
            return fresh

    async def _poll_pr(self, repo: str, number: int) -> list[Event]:
        fresh = await self.forge.get_pr(repo, number)
        if fresh is None:
            return []
        return await self._record_pr(fresh)

    async def _record_pr(
        self,
        fresh: PrSnapshot,
        *,
        only_existing: bool = False,
        before_publish: Callable[[list[Event]], None] | None = None,
    ) -> list[Event]:
        profile = await self.profiles.active(fresh.repo)
        prefix = profile.comments.command_prefix if profile else "/am"
        old = await self.store.get_snapshot(fresh.repo, fresh.number)
        if only_existing and old is None:
            return []
        changed = await sync_roles(self.store, fresh)
        if old is not None and old.fingerprint() == fresh.fingerprint():
            if old != fresh:
                await self.store.save_snapshot(fresh)
                changed = True
            if changed:
                self._notify_refreshed(fresh.repo, fresh.number)
            return []
        events = diff_snapshots(old, fresh, self.service_login, prefix)
        await self.store.save_snapshot(fresh)
        if before_publish is not None and events:
            before_publish(events)
        for event in events:
            await self.bus.publish(event)
        if not events:
            self._notify_refreshed(fresh.repo, fresh.number)
        return events

    async def _file_hashes(self, repo: str) -> dict[str, str]:
        hashes = {}
        for path in WATCHED_FILES:
            text = await self.forge.get_file(repo, path)
            hashes[path] = (
                hashlib.sha256(text.encode()).hexdigest()[:16]
                if text is not None
                else ""
            )
        return hashes

    async def _watch_files(self, repo: str, previous: dict[str, str]) -> list[Event]:
        if not previous:
            return []
        current = await self._file_hashes(repo)
        changed = sorted(p for p in current if current[p] != previous.get(p, ""))
        if not changed:
            return []
        return [
            Event(
                kind=EventKind.REPO_FILES_CHANGED,
                repo=repo,
                payload={"paths": changed},
                source="poller",
            )
        ]

    async def poll_all(self, reconcile: bool = False) -> int:
        count = 0
        for record in await self.store.list_repos():
            if not record.active or not self.serves(record.repo):
                continue
            try:
                count += len(await self.poll_repo(record.repo, reconcile))
            except Exception:
                log.exception("polling %s failed", record.repo)
        return count
