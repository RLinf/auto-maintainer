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

"""Proactive Feishu DM alerts for maintainers on actionable or failing CI (design 5.5, 5.14).

Runs in the ``io`` pool with zero agent calls:
1. When an open, non-draft PR has schedulable/actionable CI — either ready for
   the repository's ``ci_gate`` label or holding fork workflow runs that still
   need manual approval — DMs bound, non-OOO maintainers of the repository.
2. When real CI checks fail on an open, non-draft PR, DMs bound, non-OOO
   maintainers with the PR link and a concise failure summary (from recorded
   ``CiObservation``s, check summaries, or a best-effort log excerpt).

Deduplicates per PR in ``service_state`` (``ci-notify:<repo>#<number>``) and
serializes concurrent events per PR so multi-job failures or repeated polls do
not spam maintainers.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from ..domain.access import Grant, Role
from ..domain.branch_ci import (
    BranchCiNotifyState,
    BranchCiSnapshot,
    branch_ci_notify_key,
    branch_ci_state_key,
    branch_failing_checks,
    branch_rerun_targets,
    build_feishu_branch_ci_failure_card,
    evaluate_branch_checks,
)
from ..domain.ci_notify import (
    CiNotifyState,
    FailedCheckSummary,
    approval_dedupe_key,
    approval_settle_delay,
    build_feishu_ci_actionable_card,
    build_feishu_ci_failure_card,
    ci_notify_key,
    effective_schedulable_ci_state,
    failing_checks_for_alert,
    failure_dedupe_key,
    is_blocked_by_forge_rules,
    is_flaky_or_infra_observation,
    summarize_failed_check,
)
from ..domain.events import Event, EventKind
from ..domain.feishu_prefs import (
    allows_notification,
    feishu_user_prefs_key,
    parse_feishu_user_prefs,
)
from ..domain.ids import same_commit
from ..domain.merge_schedule import (
    ScheduleState,
    holding_back,
    ready_conditions,
)
from ..domain.merge_schedule import (
    state_key as schedule_state_key,
)
from ..domain.permissions import Permission
from ..domain.ports import Store
from ..domain.profile import RepoProfile
from ..domain.records import AuditEntry, CiObservation
from ..domain.run_ci import ci_view
from ..domain.snapshot import CheckRun, Mergeable, PrSnapshot, PrState
from .base import Playbook, PlaybookContext, PlaybookResult, in_scope
from .ci_automation import _approved_runs_at_head, auto_approve_action
from .dispatch_plan import load_digest_config, resolve_feishu_group_target
from .merge import gate_for

log = logging.getLogger(__name__)

MAX_LOG_LOOKUPS = 3


async def load_ci_notify_state(store: Store, repo: str, number: int) -> CiNotifyState:
    """Read a PR's stored proactive CI DM deduplication state."""
    raw = await store.get_state(ci_notify_key(repo, number))
    if not isinstance(raw, dict):
        return CiNotifyState()
    try:
        state = CiNotifyState.model_validate(raw)
        if "schedulable_notified" not in raw and state.gated_notified:
            state.schedulable_notified = True
        return state
    except Exception:
        return CiNotifyState()


async def save_ci_notify_state(
    store: Store, repo: str, number: int, state: CiNotifyState
) -> None:
    """Persist a PR's proactive CI DM deduplication state."""
    await store.set_state(ci_notify_key(repo, number), state.model_dump(mode="json"))


async def _maintainer_feishu_targets(
    ctx: PlaybookContext, profile: RepoProfile, today_iso: str
) -> list[tuple[str, str]]:
    """Return ``(login, feishu_open_id)`` pairs for bound, non-OOO maintainers of ``profile.repo``."""
    profiles = await ctx.store.list_member_dispatch(profile.repo)
    candidates = [
        p
        for p in sorted(profiles, key=lambda x: x.login.lower())
        if (p.feishu_open_id or "").strip()
        and not (p.ooo_until and p.ooo_until >= today_iso)
    ]
    if not candidates:
        return []

    named = (
        await ctx.governance.maintainers_of(profile.repo)
        if ctx.governance is not None
        else set()
    )
    named_low = {m.lower() for m in named}

    targets: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for prof in candidates:
        target = prof.feishu_open_id.strip()
        if target in seen_ids:
            continue
        perm = await ctx.permission(prof.login)
        if named_low:
            if prof.login.lower() not in named_low or not perm.at_least(
                Permission.READ
            ):
                continue
        elif not perm.at_least(profile.access.configure):
            continue
        if ctx.access_for is not None:
            effective = await ctx.access_for(prof.login, profile.repo, perm)
            if effective.role == Role.BLOCKED or not effective.can(Grant.SEE_PRS):
                continue
        prefs = parse_feishu_user_prefs(
            await ctx.store.get_state(feishu_user_prefs_key(prof.login))
        )
        if not allows_notification(prefs, "ci_alerts", is_ooo=False):
            continue
        seen_ids.add(target)
        targets.append((prof.login, target))
    return targets


async def _non_flaky_failed_checks(
    ctx: PlaybookContext, pr: PrSnapshot, checks: list[CheckRun]
) -> list[CheckRun]:
    """Exclude failed checks already diagnosed as flaky/infra or currently being
    diagnosed/retried by the merge schedule."""
    if not checks:
        return []
    raw_sched = await ctx.store.get_state(schedule_state_key(pr.repo, pr.number))
    retrying_ids: set[int] = set()
    if isinstance(raw_sched, dict):
        try:
            sched = ScheduleState.model_validate(raw_sched)
        except Exception:
            sched = None
        if sched is not None and same_commit(sched.sha, pr.head_sha):
            if sched.phase in ("diagnosing", "rerunning"):
                return []
            retrying_ids.update(sched.rerun_of)
            retrying_ids.update(sched.wait_to_rerun_checks)

    observations = await ctx.store.list_ci_observations(repo=pr.repo, sha=pr.head_sha)
    obs_by_name: dict[str, CiObservation] = {}
    for obs in observations:
        if obs.number == pr.number:
            obs_by_name[obs.check_name] = obs

    kept: list[CheckRun] = []
    for c in checks:
        if c.id in retrying_ids:
            continue
        if is_flaky_or_infra_observation(obs_by_name.get(c.name)):
            continue
        kept.append(c)
    return kept


async def _build_failure_summaries(
    ctx: PlaybookContext, pr: PrSnapshot, checks: list[CheckRun]
) -> list[FailedCheckSummary]:
    """Summarize each failing check using recorded observations, check summaries,
    or (for up to ``MAX_LOG_LOOKUPS`` checks without one) a best-effort log read."""
    observations = await ctx.store.list_ci_observations(repo=pr.repo, sha=pr.head_sha)
    obs_by_name: dict[str, CiObservation] = {}
    for obs in observations:
        if obs.number == pr.number:
            obs_by_name[obs.check_name] = obs

    summaries: list[FailedCheckSummary] = []
    log_reads = 0
    for check in checks:
        obs = obs_by_name.get(check.name)
        log_text: str | None = None
        has_obs_text = obs is not None and (
            obs.root_cause is not None or bool(obs.explanation)
        )
        if (
            not has_obs_text
            and not (check.summary or "").strip()
            and log_reads < MAX_LOG_LOOKUPS
        ):
            log_reads += 1
            try:
                log_text = await ctx.ci.log_of(pr.repo, check)
            except Exception:
                log_text = None
        summaries.append(
            summarize_failed_check(check, observation=obs, log_text=log_text)
        )
    return summaries


async def _send_dms(
    ctx: PlaybookContext,
    targets: list[tuple[str, str]],
    card: dict[str, object],
) -> list[str]:
    """Send ``card`` via Feishu DM to each target, returning logins that succeeded."""
    assert ctx.feishu is not None
    sent_to: list[str] = []
    for login, open_id in targets:
        try:
            if await ctx.feishu.send_user_card(open_id, card):
                sent_to.append(login)
        except Exception:
            log.warning(
                "proactive CI Feishu DM to %s (%s) failed",
                login,
                open_id,
                exc_info=True,
            )
    return sent_to


async def _send_group_card(
    ctx: PlaybookContext,
    group_dest: str | None,
    card: dict[str, object],
) -> bool:
    """Send ``card`` to the configured Feishu group chat (or webhook)."""
    if group_dest is None or ctx.feishu is None:
        return False
    try:
        return bool(await ctx.feishu.send_card(card, chat_id=group_dest or None))
    except Exception:
        log.warning(
            "proactive CI Feishu group send (%s) failed",
            group_dest or "webhook",
            exc_info=True,
        )
        return False


class CiNotify(Playbook):
    """Sends proactive Feishu DMs to maintainers when an open PR has actionable
    CI (ready for ``ci_gate`` or held fork workflow approval) or failing CI."""

    name = "ci_notify"
    pool = "io"
    triggers = (
        EventKind.PR_OPENED,
        EventKind.PR_SYNCHRONIZED,
        EventKind.PR_UPDATED,
        EventKind.PR_LABELED,
        EventKind.PR_REVIEW_SUBMITTED,
        EventKind.CHECKS_UPDATED,
        EventKind.CHECKS_COMPLETED,
        EventKind.PR_RECONCILED,
        EventKind.BRANCH_CHECKS_FAILED,
    )

    def __init__(self) -> None:
        self._locks: dict[tuple[str, int], asyncio.Lock] = {}

    def _lock(self, repo: str, number: int) -> asyncio.Lock:
        return self._locks.setdefault((repo, number), asyncio.Lock())

    def accepts(self, event: Event, profile: RepoProfile | None) -> bool:
        if event.kind == EventKind.BRANCH_CHECKS_FAILED:
            return profile is not None and bool(event.repo)
        return profile is not None and bool(event.repo) and bool(event.number)

    def key(self, event: Event) -> str:
        if event.kind == EventKind.BRANCH_CHECKS_FAILED:
            return f"ci_notify:{event.repo}:branch:{event.id}"
        return f"ci_notify:{event.repo}#{event.number}:{event.id}"

    async def run(self, ctx: PlaybookContext, event: Event) -> PlaybookResult:
        if ctx.feishu is None:
            return PlaybookResult(result={"skipped": "feishu disabled"})
        if ctx.service.standby:
            return PlaybookResult(result={"skipped": "standby host"})
        profile = ctx.require_profile()
        assert event.repo
        if ctx.service.dev_mode and ctx.service.sandbox_repo != profile.repo:
            return PlaybookResult(result={"skipped": "dev mode"})

        status = await ctx.feishu.status()
        if not status.get("app_configured") and not status.get("webhook_configured"):
            return PlaybookResult(result={"skipped": "feishu app not configured"})

        cfg = await load_digest_config(ctx.store, profile.repo)
        if not cfg.get("ci_dm_alerts", True):
            return PlaybookResult(result={"skipped": "ci_dm_alerts disabled"})

        if event.kind == EventKind.BRANCH_CHECKS_FAILED:
            return await self._run_branch_ci(ctx, event, profile, status, cfg)

        assert event.number

        pr = await ctx.forge.get_pr(event.repo, event.number)
        if (
            pr is None
            or pr.state != PrState.OPEN
            or pr.is_draft
            or not in_scope(pr, profile)
        ):
            return PlaybookResult(
                result={"skipped": "not open, draft, or out of scope"}
            )

        today_iso = ctx.clock.now().date().isoformat()
        targets = (
            await _maintainer_feishu_targets(ctx, profile, today_iso)
            if status.get("app_configured")
            else []
        )
        group_dest = (
            await resolve_feishu_group_target(ctx.store, profile.repo, status, cfg=cfg)
            if cfg.get("ci_group_alerts", True)
            else None
        )
        if not targets and group_dest is None:
            return PlaybookResult(result={"skipped": "no bound maintainers or group"})

        lang = str(cfg.get("language") or "zh")
        base_url = str(ctx.service.base_url or "").rstrip("/")
        dash_url = f"{base_url}/pr/{pr.repo}/{pr.number}" if base_url else ""
        author_open_id = ""
        if pr.author:
            for prof in await ctx.store.list_member_dispatch(pr.repo):
                if prof.login.lower() == pr.author.lower() and (
                    prof.feishu_open_id or ""
                ).strip().lower().startswith("ou_"):
                    author_open_id = prof.feishu_open_id.strip()
                    break

        async with self._lock(pr.repo, pr.number):
            state = await load_ci_notify_state(ctx.store, pr.repo, pr.number)
            before = state.model_copy(deep=True)
            arm = await ctx.store.get_arm(pr.repo, pr.number)
            gate_label = profile.label_for("ci_gate")
            view = ci_view(pr, gate_label, profile.ci.start)

            if view.state != "gated":
                state.gated_notified = False
            if view.state == "passed" or arm is None:
                state.approval_key = ""
                state.failure_key = ""
            if arm is not None:
                state.gated_notified = False
                state.schedulable_notified = False

            sent_kinds: list[str] = []
            dms_sent = 0
            group_sent = 0

            # 1. CI failure alert (DMs only for scheduled PRs, excluding flaky/infra
            # and active retries; the Feishu group receives only diagnosed, non-flaky,
            # post-retry merge failures via `feishu_notify` to avoid group spam).
            raw_failed = (
                failing_checks_for_alert(pr, profile, view) if arm is not None else []
            )
            failed = await _non_flaky_failed_checks(ctx, pr, raw_failed)
            if failed:
                fkey = failure_dedupe_key(pr.head_sha, failed)
                if fkey and fkey != state.failure_key:
                    summaries = await _build_failure_summaries(ctx, pr, failed)
                    fresh = await ctx.forge.get_pr(pr.repo, pr.number)
                    fresh_arm = await ctx.store.get_arm(pr.repo, pr.number)
                    if (
                        fresh is None
                        or fresh.state != PrState.OPEN
                        or fresh.is_draft
                        or fresh.head_sha != pr.head_sha
                        or fresh_arm is None
                    ):
                        if state != before:
                            await save_ci_notify_state(
                                ctx.store, pr.repo, pr.number, state
                            )
                        return PlaybookResult(
                            result={"skipped": "pr state changed before send"}
                        )
                    card = build_feishu_ci_failure_card(
                        fresh,
                        summaries,
                        dashboard_url=dash_url,
                        author_open_id=author_open_id,
                        language=lang,
                    )
                    sent_to = await _send_dms(ctx, targets, card)
                    if sent_to:
                        state.failure_key = fkey
                        dms_sent += len(sent_to)
                        sent_kinds.append("failed")
                        await ctx.store.add_audit(
                            AuditEntry(
                                kind="ci_notify",
                                repo=pr.repo,
                                number=pr.number,
                                actor="service",
                                summary=(
                                    f"sent Feishu CI failure DM for #{pr.number} "
                                    f"({len(failed)} failed check(s)) to {len(sent_to)} maintainer(s)"
                                ),
                                data={
                                    "kind": "failed",
                                    "checks": [c.name for c in failed[:10]],
                                    "recipients": sent_to,
                                    "group_sent": False,
                                },
                            )
                        )

            # 2a. Held fork workflow approval alert (only for scheduled PRs in
            # the Merge Schedule with auto CI, deduplicated once per head SHA so
            # staggered workflow runs never spam duplicate DMs).
            if view.state == "approval" and view.held and arm is not None and arm.auto:
                approved = await _approved_runs_at_head(ctx.store, pr)
                held = [c for c in view.held if c.run_id and c.run_id not in approved]
                run_ids = sorted({c.run_id for c in held if c.run_id})
                workflows = sorted({c.workflow or c.name for c in held})
                if run_ids:
                    auto_handled = False
                    skip_note = ""
                    if profile.ci.start.auto_approve.enabled:
                        action, decision = await auto_approve_action(
                            ctx,
                            profile,
                            pr,
                            run_ids,
                            workflows,
                            arm=arm,
                            require_auto_level=True,
                        )
                        if action is not None:
                            auto_handled = True
                        elif decision.reason:
                            skip_note = decision.reason
                    if not auto_handled:
                        akey = approval_dedupe_key(pr.head_sha, run_ids)
                        prev_sha = state.approval_key.split(":", 1)[0]
                        if akey and prev_sha != pr.head_sha:
                            fresh = await ctx.forge.get_pr(pr.repo, pr.number)
                            fresh_arm = await ctx.store.get_arm(pr.repo, pr.number)
                            if (
                                fresh is None
                                or fresh.state != PrState.OPEN
                                or fresh.is_draft
                                or fresh.head_sha != pr.head_sha
                                or fresh_arm is None
                            ):
                                if state != before:
                                    await save_ci_notify_state(
                                        ctx.store, pr.repo, pr.number, state
                                    )
                                return PlaybookResult(
                                    result={"skipped": "pr state changed before send"}
                                )
                            approve_url = next(
                                (c.details_url for c in held if c.details_url),
                                None,
                            ) or (f"{fresh.url}/checks" if fresh.url else None)
                            card = build_feishu_ci_actionable_card(
                                fresh,
                                kind="approval",
                                workflows=workflows,
                                approve_url=approve_url,
                                note=skip_note,
                                dashboard_url=dash_url,
                                author_open_id=author_open_id,
                                language=lang,
                            )
                            sent_to = await _send_dms(ctx, targets, card)
                            sent_grp = await _send_group_card(ctx, group_dest, card)
                            if sent_to or sent_grp:
                                state.approval_key = akey
                                dms_sent += len(sent_to)
                                group_sent += int(sent_grp)
                                sent_kinds.append("approval")
                                await ctx.store.add_audit(
                                    AuditEntry(
                                        kind="ci_notify",
                                        repo=pr.repo,
                                        number=pr.number,
                                        actor="service",
                                        summary=(
                                            f"sent Feishu held-CI approval alert for #{pr.number} "
                                            f"({', '.join(workflows)}) to {len(sent_to)} maintainer(s)"
                                            + (" + group" if sent_grp else "")
                                        ),
                                        data={
                                            "kind": "approval",
                                            "run_ids": run_ids,
                                            "workflows": workflows,
                                            "recipients": sent_to,
                                            "group_sent": sent_grp,
                                        },
                                    )
                                )

            # 2b. Ready-to-schedule alert — strictly aligned with the Merge Schedule's
            # "Ready to schedule" queue (``holding_back == []``), whether the PR lacks
            # a ``ci_gate`` label, has no ``ci_gate`` configured, or already ran CI.
            if arm is None and profile.merge.enabled:
                info = await ctx.forge.get_repo(pr.repo)
                gate = await gate_for(ctx, profile, info, pr, None)
                effective_ci_state = effective_schedulable_ci_state(view, gate)
                schedulable = not holding_back(
                    gate, ready_conditions(profile)
                ) and not is_blocked_by_forge_rules(
                    pr, profile, info, effective_ci_state
                )
                if not schedulable:
                    state.gated_notified = False
                    state.schedulable_notified = False
                else:
                    is_gated = effective_ci_state == "gated" and bool(gate_label)
                    should_send = (
                        not state.gated_notified
                        if is_gated
                        else not state.schedulable_notified
                    )
                    if should_send:
                        settle_delay = approval_settle_delay(
                            pr,
                            ctx.clock.now(),
                            effective_ci_state=effective_ci_state,
                        )
                        if settle_delay is not None:
                            if state != before:
                                await save_ci_notify_state(
                                    ctx.store, pr.repo, pr.number, state
                                )
                            return PlaybookResult(
                                retry_after=settle_delay,
                                result={"deferred": "recent approval settle window"},
                            )
                        fresh = await ctx.forge.get_pr(pr.repo, pr.number)
                        fresh_arm = await ctx.store.get_arm(pr.repo, pr.number)
                        fresh_view = (
                            ci_view(fresh, gate_label, profile.ci.start)
                            if fresh is not None
                            else None
                        )
                        if (
                            fresh is None
                            or fresh_view is None
                            or fresh.state != PrState.OPEN
                            or fresh.is_draft
                            or fresh.head_sha != pr.head_sha
                            or fresh_arm is not None
                            or (
                                fresh.mergeable == Mergeable.CONFLICTING
                                and "no_conflict" in ready_conditions(profile)
                            )
                            or fresh.review_decision != pr.review_decision
                            or (is_gated and gate_label and gate_label in fresh.labels)
                            or (
                                effective_ci_state == "passed"
                                and fresh_view.state != "passed"
                            )
                            or is_blocked_by_forge_rules(
                                fresh, profile, info, effective_ci_state
                            )
                        ):
                            state.gated_notified = False
                            state.schedulable_notified = False
                            if state != before:
                                await save_ci_notify_state(
                                    ctx.store, pr.repo, pr.number, state
                                )
                            return PlaybookResult(
                                result={"skipped": "pr state changed before send"}
                            )
                        card_kind: Literal["gated", "schedulable"] = (
                            "gated" if is_gated else "schedulable"
                        )
                        card = build_feishu_ci_actionable_card(
                            fresh,
                            kind=card_kind,
                            gate_label=gate_label if is_gated else None,
                            ci_state=effective_ci_state,
                            dashboard_url=dash_url,
                            author_open_id=author_open_id,
                            language=lang,
                        )
                        sent_to = await _send_dms(ctx, targets, card)
                        sent_grp = await _send_group_card(ctx, group_dest, card)
                        if sent_to or sent_grp:
                            state.schedulable_notified = True
                            if is_gated:
                                state.gated_notified = True
                            dms_sent += len(sent_to)
                            group_sent += int(sent_grp)
                            sent_kinds.append(card_kind)
                            detail = (
                                f"ready for {gate_label}"
                                if is_gated
                                else f"ready to schedule (ci={effective_ci_state})"
                            )
                            await ctx.store.add_audit(
                                AuditEntry(
                                    kind="ci_notify",
                                    repo=pr.repo,
                                    number=pr.number,
                                    actor="service",
                                    summary=(
                                        f"sent Feishu actionable-CI alert for #{pr.number} "
                                        f"({detail}) to {len(sent_to)} maintainer(s)"
                                        + (" + group" if sent_grp else "")
                                    ),
                                    data={
                                        "kind": card_kind,
                                        "gate_label": gate_label if is_gated else None,
                                        "ci_state": effective_ci_state,
                                        "recipients": sent_to,
                                        "group_sent": sent_grp,
                                    },
                                )
                            )

            if state != before:
                await save_ci_notify_state(ctx.store, pr.repo, pr.number, state)

        return PlaybookResult(
            result={"sent": sent_kinds, "dms_sent": dms_sent, "group_sent": group_sent}
        )

    async def _run_branch_ci(
        self,
        ctx: PlaybookContext,
        event: Event,
        profile: RepoProfile,
        status: dict[str, object],
        cfg: dict[str, object],
    ) -> PlaybookResult:
        repo = profile.repo
        today_iso = ctx.clock.now().date().isoformat()
        targets = (
            await _maintainer_feishu_targets(ctx, profile, today_iso)
            if status.get("app_configured")
            else []
        )
        group_dest = (
            await resolve_feishu_group_target(ctx.store, repo, status, cfg=cfg)
            if cfg.get("ci_group_alerts", True)
            else None
        )
        if not targets and group_dest is None:
            return PlaybookResult(result={"skipped": "no bound maintainers or group"})

        raw_snap = await ctx.store.get_state(branch_ci_state_key(repo))
        snap: BranchCiSnapshot | None = None
        if isinstance(raw_snap, dict):
            try:
                snap = BranchCiSnapshot.model_validate(raw_snap)
            except Exception:
                snap = None
        if snap is None or (event.sha and snap.sha != event.sha):
            info = await ctx.forge.get_repo(repo)
            branch = str(event.payload.get("branch") or info.default_branch or "main")
            sha = (
                event.sha
                or info.default_branch_sha
                or await ctx.forge.default_branch_sha(repo)
            )
            checks = await ctx.forge.commit_checks(repo, sha)
            st, real_failed, cancelled, running, passed, latest = (
                evaluate_branch_checks(checks, profile)
            )
            snap = BranchCiSnapshot(
                repo=repo,
                branch=branch,
                sha=sha,
                state=st,
                passed=passed,
                running=running,
                failed=real_failed,
                cancelled=cancelled,
                checks=latest,
                checked_at=ctx.clock.now(),
            )

        raw_failed = branch_failing_checks(snap.checks, profile)
        if not raw_failed:
            return PlaybookResult(
                result={"skipped": "no failing default-branch checks"}
            )

        observations = await ctx.store.list_ci_observations(repo=repo, sha=snap.sha)
        obs_by_name: dict[str, CiObservation] = {}
        for obs in observations:
            if obs.number is None:
                obs_by_name[obs.check_name] = obs
        failed = [
            c
            for c in raw_failed
            if not is_flaky_or_infra_observation(obs_by_name.get(c.name))
        ]
        if not failed:
            return PlaybookResult(
                result={"skipped": "default-branch failures already marked flaky/infra"}
            )

        lang = str(cfg.get("language") or "zh")
        base_url = str(ctx.service.base_url or "").rstrip("/")
        author_open_ids: dict[str, str] = {}
        for prof in await ctx.store.list_member_dispatch(repo):
            oid = (prof.feishu_open_id or "").strip()
            if oid.lower().startswith("ou_"):
                author_open_ids[prof.login.lower()] = oid

        async with self._lock(repo, 0):
            raw_state = await ctx.store.get_state(branch_ci_notify_key(repo))
            try:
                bstate = (
                    BranchCiNotifyState.model_validate(raw_state)
                    if isinstance(raw_state, dict)
                    else BranchCiNotifyState()
                )
            except Exception:
                bstate = BranchCiNotifyState()
            fkey = failure_dedupe_key(snap.sha, failed)
            if not fkey or fkey == bstate.failure_key:
                return PlaybookResult(result={"skipped": "already notified for sha"})

            summaries: list[FailedCheckSummary] = []
            log_reads = 0
            for check in failed:
                obs = obs_by_name.get(check.name)
                log_text: str | None = None
                has_obs_text = obs is not None and (
                    obs.root_cause is not None or bool(obs.explanation)
                )
                if (
                    not has_obs_text
                    and not (check.summary or "").strip()
                    and log_reads < MAX_LOG_LOOKUPS
                ):
                    log_reads += 1
                    try:
                        log_text = await ctx.ci.log_of(repo, check)
                    except Exception:
                        log_text = None
                summaries.append(
                    summarize_failed_check(check, observation=obs, log_text=log_text)
                )

            card = build_feishu_branch_ci_failure_card(
                snap,
                summaries,
                dashboard_url=base_url,
                author_open_ids=author_open_ids,
                has_rerunnable=bool(branch_rerun_targets(snap.checks, profile)),
                language=lang,
            )
            sent_to = await _send_dms(ctx, targets, card)
            sent_grp = await _send_group_card(ctx, group_dest, card)
            if sent_to or sent_grp:
                bstate.failure_key = fkey
                bstate.notified_at = ctx.clock.now().isoformat()
                await ctx.store.set_state(
                    branch_ci_notify_key(repo), bstate.model_dump(mode="json")
                )
                await ctx.store.add_audit(
                    AuditEntry(
                        kind="branch_ci_notify",
                        repo=repo,
                        actor="service",
                        summary=(
                            f"sent Feishu default-branch CI failure alert for {repo} ({snap.branch}@{snap.sha[:8]}, "
                            f"{len(failed)} failed check(s)) to {len(sent_to)} maintainer(s)"
                            + (" + group" if sent_grp else "")
                        ),
                        data={
                            "branch": snap.branch,
                            "sha": snap.sha,
                            "checks": [c.name for c in failed],
                            "recipients": sent_to,
                            "group_sent": sent_grp,
                        },
                    )
                )
            return PlaybookResult(
                result={
                    "sent": ["branch_failed"] if (sent_to or sent_grp) else [],
                    "dms_sent": len(sent_to),
                    "group_sent": int(sent_grp),
                }
            )
