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

"""Repository-level CI automation (design 5.5):

1. Configurable automatic approval of held fork PR workflow runs
   (``ci.start.auto_approve``), acting explicitly as the maintainer named in
   ``by`` only when configured trust conditions hold, workflow files are not
   modified (unless opted in), and ``by`` still maintains the repository and is
   signed in.
2. Failed-CI runner priority (``ci.priority``): records which workflows and
   jobs failed in a PR's previous CI round, orders those runs first, and when
   retriggered runs for them queue waiting for a runner while other PRs occupy
   CI machines, emits ``ci.cancel`` for lower-priority PRs' unfinished runs
   (governed by ``policy[ci.cancel]``).
"""

from __future__ import annotations

from ..domain.actions import (
    Action,
    ActionHints,
    ActionKind,
    ActionStatus,
    ApproveRunsPayload,
    Autonomy,
    CancelRunsPayload,
    Provenance,
    make_action,
)
from ..domain.events import Event, EventKind
from ..domain.ids import same_commit
from ..domain.merge_gate import MergeArm
from ..domain.merge_schedule import ACTIVE, ScheduleState, position, state_key
from ..domain.permissions import Permission
from ..domain.ports import Store
from ..domain.profile import RepoProfile
from ..domain.run_ci import (
    AutoApproveDecision,
    AutoApproveFacts,
    PreemptCandidate,
    PriorCiFailure,
    ci_view,
    evaluate_ci_auto_approve,
    failed_ci_from_checks,
    failed_ci_key,
    head_approved_by_review,
    pending_failed_runs,
    plan_ci_preemption,
    prioritize_run_order,
    priority_eligible,
    unfinished_run_states,
)
from ..domain.snapshot import PrSnapshot, PrState
from ..policy.engine import PolicyFacts, level_for
from .base import Playbook, PlaybookContext, PlaybookResult, in_scope


async def load_prior_failure(
    store: Store, repo: str, number: int
) -> PriorCiFailure | None:
    """Read the PR's most recent recorded CI failure summary, if any."""
    raw = await store.get_state(failed_ci_key(repo, number))
    if not isinstance(raw, dict):
        return None
    try:
        return PriorCiFailure.model_validate(raw)
    except Exception:
        return None


async def update_prior_failure(
    store: Store, pr: PrSnapshot, profile: RepoProfile
) -> PriorCiFailure | None:
    """Record newly failed workflows and jobs for ``pr``, or clear them once
    its CI passes at its current head. Returns the resulting record."""
    gate_label = profile.label_for("ci_gate")
    view = ci_view(pr, gate_label, profile.ci.start)
    key = failed_ci_key(pr.repo, pr.number)
    existing = await load_prior_failure(store, pr.repo, pr.number)
    if view.failed:
        workflows, jobs = failed_ci_from_checks(pr, gate_label, profile.ci.start)
        if existing is not None and same_commit(existing.sha, pr.head_sha):
            workflows = sorted({*existing.workflows, *workflows})
            jobs = sorted({*existing.jobs, *jobs})
        updated = PriorCiFailure(sha=pr.head_sha, workflows=workflows, jobs=jobs)
        if updated != existing:
            await store.set_state(key, updated.model_dump(mode="json"))
        return updated
    if view.state == "passed" and existing is not None:
        await store.set_state(key, None)
        return None
    return existing


async def _approved_runs_at_head(store: Store, pr: PrSnapshot) -> set[int]:
    records = await store.list_actions(
        repo=pr.repo,
        number=pr.number,
        kinds=[ActionKind.CI_APPROVE_RUN],
        statuses=[ActionStatus.EXECUTED],
    )
    return {
        int(run_id)
        for r in records
        if same_commit(r.action.head_sha, pr.head_sha)
        for run_id in (r.action.payload.get("run_ids") or [])
    }


async def _can_auto_approve_as(
    ctx: PlaybookContext, profile: RepoProfile, login: str
) -> bool:
    """Whether ``login`` still maintains ``profile.repo`` with write access and
    has a dashboard GitHub sign-in that can approve workflow runs."""
    perm = await ctx.permission(login)
    if not perm.at_least(Permission.WRITE):
        return False
    named = (
        await ctx.governance.maintainers_of(profile.repo) if ctx.governance else set()
    )
    if named:
        if login.lower() not in {m.lower() for m in named}:
            return False
    elif not perm.at_least(profile.access.configure):
        return False
    check = ctx.service.can_post_as
    return check is not None and await check(login)


async def _gather_approve_facts(
    ctx: PlaybookContext,
    profile: RepoProfile,
    pr: PrSnapshot,
    arm: MergeArm | None,
) -> AutoApproveFacts:
    author_team = await ctx.author_is_team(pr)
    approvals = await ctx.store.list_actions(
        repo=pr.repo,
        number=pr.number,
        kinds=[ActionKind.CI_APPROVE_RUN],
        statuses=[ActionStatus.EXECUTED],
    )
    manual_approvals = [
        r for r in approvals if r.post_as and not r.action.payload.get("auto")
    ]
    pr_approved_once = bool(manual_approvals) or (arm is not None and not arm.auto)
    head_approved = any(
        same_commit(r.action.head_sha, pr.head_sha) for r in manual_approvals
    ) or (
        arm is not None
        and not arm.auto
        and not arm.unseen
        and same_commit(arm.sha, pr.head_sha)
    )
    if not head_approved:
        fixes = await ctx.store.list_actions(
            repo=pr.repo,
            number=pr.number,
            kinds=[ActionKind.PR_FIX],
            statuses=[ActionStatus.EXECUTED],
        )
        head_approved = any(
            r.post_as and same_commit(r.external_ref.get("sha"), pr.head_sha)
            for r in fixes
        )
    if not head_approved and pr.reviews:
        reviewers = {r.author for r in pr.reviews}
        perms = {login: await ctx.permission(login) for login in reviewers}
        head_approved = head_approved_by_review(pr, perms)
    return AutoApproveFacts(
        author_is_team=author_team,
        scheduled=arm is not None,
        pr_approved_once=pr_approved_once,
        head_approved=head_approved,
    )


async def auto_approve_action(
    ctx: PlaybookContext,
    profile: RepoProfile,
    pr: PrSnapshot,
    run_ids: list[int],
    workflows: list[str],
    *,
    arm: MergeArm | None = None,
    prior: PriorCiFailure | None = None,
    require_auto_level: bool = False,
) -> tuple[Action | None, AutoApproveDecision]:
    """Build an auto-approved ``ci.approve_run`` action for ``pr`` when
    ``ci.start.auto_approve`` allows it, or ``(None, decision)`` explaining why
    manual approval is still required.

    ``require_auto_level`` is set by callers (such as ``MergePlaybook``) that
    only want to replace their own manual proposal when the action will run
    automatically rather than stop at ``propose``.
    """
    cfg = profile.ci.start.auto_approve
    if not cfg.enabled or not run_ids:
        return None, AutoApproveDecision(
            allowed=False, reason="ci.start.auto_approve is disabled"
        )
    if arm is None:
        arm = await ctx.store.get_arm(pr.repo, pr.number)
    facts = await _gather_approve_facts(ctx, profile, pr, arm)
    decision = evaluate_ci_auto_approve(pr, cfg, facts)
    if not decision.allowed:
        return None, decision
    who = cfg.by
    assert who
    if not await _can_auto_approve_as(ctx, profile, who):
        return None, AutoApproveDecision(
            allowed=False,
            reason=f"{who} is not an active signed-in maintainer of {pr.repo}",
        )
    policy_facts = PolicyFacts(
        author_is_team=facts.author_is_team,
        changed_paths=pr.paths,
    )
    level = level_for(ActionKind.CI_APPROVE_RUN, profile, policy_facts)
    if level == Autonomy.OFF or (require_auto_level and level == Autonomy.PROPOSE):
        return None, AutoApproveDecision(
            allowed=False,
            reason=f"policy.ci.approve_run={level}",
        )
    ordered_ids = prioritize_run_order(run_ids, pr.checks, prior, profile.ci.start)
    action = make_action(
        ActionKind.CI_APPROVE_RUN,
        pr.repo,
        ApproveRunsPayload(
            run_ids=ordered_ids,
            workflows=workflows,
            auto=True,
            reason=decision.reason,
        ),
        number=pr.number,
        head_sha=pr.head_sha,
        discriminator="auto-approve:" + ",".join(str(r) for r in ordered_ids),
        rationale=f"auto-approving held CI ({decision.reason}); authorized by {who}",
        draft_for=who,
        provenance=Provenance(playbook="ci_automation", requested_by=who),
        hints=ActionHints(
            author_is_team=facts.author_is_team,
            changed_paths=pr.paths,
        ),
    )
    return action, decision


async def _schedule_state(store: Store, repo: str, number: int) -> ScheduleState:
    raw = await store.get_state(state_key(repo, number))
    return (
        ScheduleState.model_validate(raw) if isinstance(raw, dict) else ScheduleState()
    )


async def preemption_actions(
    ctx: PlaybookContext,
    profile: RepoProfile,
    pr: PrSnapshot,
    *,
    prior: PriorCiFailure | None = None,
) -> list[Action]:
    """Build ``ci.cancel`` actions for other PRs' unfinished runs when ``pr``'s
    previously failed CI is queued waiting for a runner under ``ci.priority``."""
    cfg = profile.ci.priority
    if not cfg.enabled:
        return []
    gate_label = profile.label_for("ci_gate")
    arm = await ctx.store.get_arm(pr.repo, pr.number)
    if not priority_eligible(pr, arm is not None, cfg, gate_label):
        return []
    if prior is None:
        prior = await load_prior_failure(ctx.store, pr.repo, pr.number)
    pending = pending_failed_runs(pr, prior, profile.ci.start)
    if not pending:
        return []
    arms = {a.number: a for a in await ctx.store.list_arms(pr.repo)}
    states = {n: await _schedule_state(ctx.store, pr.repo, n) for n in arms}
    subject_state = states.get(pr.number)
    subject = PreemptCandidate(
        pr=pr,
        scheduled=arm is not None,
        active_turn=bool(subject_state and subject_state.phase in ACTIVE),
        position=position(arm) if arm is not None else None,
        pending_failed=pending,
        unfinished=unfinished_run_states(pr.checks),
    )
    open_prs = await ctx.forge.list_open_prs(pr.repo)
    others: list[PreemptCandidate] = []
    for other in open_prs:
        if other.number == pr.number or other.state != PrState.OPEN:
            continue
        other_unfinished = unfinished_run_states(other.checks)
        if not other_unfinished:
            continue
        other_arm = arms.get(other.number)
        other_state = states.get(other.number)
        other_prior = await load_prior_failure(ctx.store, pr.repo, other.number)
        others.append(
            PreemptCandidate(
                pr=other,
                scheduled=other_arm is not None,
                active_turn=bool(other_state and other_state.phase in ACTIVE),
                position=position(other_arm) if other_arm is not None else None,
                pending_failed=pending_failed_runs(
                    other, other_prior, profile.ci.start
                ),
                unfinished=other_unfinished,
            )
        )
    targets = plan_ci_preemption(subject, others, cfg, gate_label)
    actions: list[Action] = []
    for target in targets:
        actions.append(
            make_action(
                ActionKind.CI_CANCEL,
                pr.repo,
                CancelRunsPayload(
                    run_ids=target.run_ids,
                    workflows=target.workflows,
                    reason=target.reason[:500],
                ),
                number=target.pr.number,
                head_sha=target.pr.head_sha,
                discriminator=(
                    f"preempt:{pr.number}:" + ",".join(str(r) for r in target.run_ids)
                ),
                rationale=target.reason,
                provenance=Provenance(playbook="ci_automation"),
                hints=ActionHints(
                    author_is_team=await ctx.author_is_team(target.pr),
                    changed_paths=target.pr.paths,
                ),
            )
        )
    return actions


class CiAutomation(Playbook):
    """Handles repository-configured CI automation outside agent runs:
    automatic approval of held fork workflows (``ci.start.auto_approve``) and
    failed-CI runner priority preemption (``ci.priority``)."""

    name = "ci_automation"
    pool = "io"
    triggers = (
        EventKind.PR_OPENED,
        EventKind.PR_SYNCHRONIZED,
        EventKind.PR_LABELED,
        EventKind.PR_REVIEW_SUBMITTED,
        EventKind.CHECKS_UPDATED,
        EventKind.CHECKS_COMPLETED,
        EventKind.PR_RECONCILED,
    )

    def accepts(self, event: Event, profile: RepoProfile | None) -> bool:
        if profile is None or not event.number:
            return False
        return bool(
            profile.ci.start.auto_approve.enabled or profile.ci.priority.enabled
        )

    def key(self, event: Event) -> str:
        return f"ci_automation:{event.repo}#{event.number}:{event.id}"

    async def run(self, ctx: PlaybookContext, event: Event) -> PlaybookResult:
        profile = ctx.require_profile()
        assert event.repo and event.number
        pr = await ctx.forge.get_pr(event.repo, event.number)
        if pr is None or pr.state != PrState.OPEN or not in_scope(pr, profile):
            return PlaybookResult(result={"skipped": "not open or out of scope"})

        prior = await update_prior_failure(ctx.store, pr, profile)
        actions: list[Action] = []
        result: dict[str, object] = {}

        if profile.ci.start.auto_approve.enabled:
            view = ci_view(pr, profile.label_for("ci_gate"), profile.ci.start)
            if view.state == "approval" and view.held:
                approved = await _approved_runs_at_head(ctx.store, pr)
                held = [c for c in view.held if c.run_id and c.run_id not in approved]
                run_ids = sorted({c.run_id for c in held if c.run_id})
                workflows = sorted({c.workflow or c.name for c in held})
                if run_ids:
                    action, decision = await auto_approve_action(
                        ctx, profile, pr, run_ids, workflows, prior=prior
                    )
                    if action is not None:
                        actions.append(action)
                        result["auto_approved"] = action.payload["run_ids"]
                        result["auto_approve_reason"] = decision.reason
                    else:
                        result["auto_approve_skipped"] = decision.reason

        if profile.ci.priority.enabled:
            cancels = await preemption_actions(ctx, profile, pr, prior=prior)
            if cancels:
                actions.extend(cancels)
                result["preempted"] = [a.number for a in cancels]

        return PlaybookResult(actions=actions, result=result)
