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


"""A PR's CI at its head commit as the service reads it, and what "Run CI" does.

A head often has several runs of one workflow: a push and a label each start one,
a rerun adds an attempt, and a concurrency group cancels the run a newer one
replaced. Only the newest run of each workflow counts (``latest_checks``), as it
does for the forge's own required checks. A repository's gate jobs (``ci.start``:
they fail on purpose when CI was not asked for) and summary jobs (they only report
the others) never count as failures of their own (``ci_view``).

"Run CI" is the one step that gets CI going: the gate label when the repository
starts its full CI on one and the PR lacks it, approving the workflows the forge
holds for a maintainer, or rerunning the runs that failed. A run a gate job stopped
is never rerun: a rerun replays the event it started from, labels and all.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, Field

from .ids import same_commit
from .permissions import Permission
from .profile import CiAutoApprove, CiPriority, CiStart, RepoProfile
from .snapshot import (
    FAILED_CONCLUSIONS,
    CheckConclusion,
    CheckRun,
    CheckStatus,
    CiVerdict,
    Mergeable,
    PrSnapshot,
    ReviewEventState,
    ci_verdict,
)

FAILED = {
    CheckConclusion.FAILURE,
    CheckConclusion.CANCELLED,
    CheckConclusion.TIMED_OUT,
    CheckConclusion.STARTUP_FAILURE,
}


def latest_checks(checks: list[CheckRun]) -> list[CheckRun]:
    """``checks`` without the ones a newer run superseded: for each workflow, only
    its newest run (the highest run id), and in it the newest check of each name (a
    rerun's attempt); a check outside any workflow run (a commit status, another
    app's check), the newest of each name."""
    newest_run: dict[str, int] = {}
    for c in checks:
        if c.workflow and c.run_id is not None:
            newest_run[c.workflow] = max(newest_run.get(c.workflow, c.run_id), c.run_id)
    kept: dict[tuple[str, str], CheckRun] = {}
    for c in checks:
        if c.workflow and c.run_id is not None and c.run_id != newest_run[c.workflow]:
            continue
        before = kept.get(_key(c))
        if before is None or (c.run_attempt or 0, c.id) > (
            before.run_attempt or 0,
            before.id,
        ):
            kept[_key(c)] = c
    return [c for c in checks if kept.get(_key(c)) is c]


def _key(c: CheckRun) -> tuple[str, str]:
    if c.workflow and c.run_id is not None:
        return (f"run:{c.run_id}", c.name)
    return (f"other:{c.workflow or ''}", c.name)


class CiView(BaseModel):
    """A PR's CI at its head, from its newest runs."""

    state: Literal[
        "none", "gated", "stopped", "approval", "running", "failed", "passed"
    ]
    """``none``: nothing ran. ``gated``: the gate label is missing. ``stopped``: the
    newest run stopped at a gate job although the label is there now, and no run
    started since. ``approval``: the forge holds workflows for a maintainer.
    ``running``: checks are still going. ``failed``: checks failed (``failed``).
    ``passed``: every check ended well."""
    failed: list[CheckRun] = Field(default_factory=list)
    """The failures to look into, whatever the state: never a gate or summary job,
    unless a summary job failed with nothing else to show for it."""
    cancelled: list[CheckRun] = Field(default_factory=list)
    """Checks of the newest runs that were cancelled."""
    running: int = 0
    passed: int = 0
    label: str | None = None
    held: list[CheckRun] = Field(default_factory=list)
    """Checks the forge holds until a maintainer approves running them."""


def _named(check: CheckRun, names: set[str]) -> bool:
    """Whether ``check`` matches a job name in ``names``, including reusable
    workflow jobs formatted as ``caller / job``."""
    low = check.name.lower()
    return low in names or low.split(" / ")[-1] in names


def stopped_runs(checks: list[CheckRun], start: CiStart | None = None) -> set[int]:
    """Run ids among ``latest_checks(checks)`` that stopped at a gate job
    (``ci.start.gate_jobs``, excluding ``summary_jobs``): rerunning them replays
    the event they started from, labels and all, so they are never rerun."""
    if start is None or not start.gate_jobs:
        return set()
    gates = {j.lower() for j in start.gate_jobs}
    summaries = {j.lower() for j in start.summary_jobs}
    return {
        c.run_id
        for c in latest_checks(checks)
        if c.run_id is not None
        and c.status == CheckStatus.COMPLETED
        and c.failed
        and _named(c, gates)
        and not _named(c, summaries)
    }


def ci_view(
    pr: PrSnapshot, gate_label: str | None, start: CiStart | None = None
) -> CiView:
    """``pr``'s CI as the repository runs it: ``gate_label`` is the label of the
    profile's ``ci_gate`` role, ``start`` its ``ci.start``."""
    start = start or CiStart()
    gates = {j.lower() for j in start.gate_jobs}
    summaries = {j.lower() for j in start.summary_jobs}
    optional = {j.lower() for j in start.optional_checks}
    checks = latest_checks(pr.checks)

    held = [c for c in checks if c.awaiting_approval]
    done = [c for c in checks if c.status == CheckStatus.COMPLETED]
    failed = [c for c in done if c.failed]
    cancelled = [c for c in done if c.conclusion == CheckConclusion.CANCELLED]
    real = [
        c
        for c in failed
        if not _named(c, gates) and not _named(c, summaries) and not _named(c, optional)
    ]
    stopped = [c for c in failed if _named(c, gates) and not _named(c, summaries)]
    running = sum(1 for c in checks if c.status != CheckStatus.COMPLETED)
    passed = sum(
        1
        for c in done
        if c.conclusion
        in (CheckConclusion.SUCCESS, CheckConclusion.NEUTRAL, CheckConclusion.SKIPPED)
    )
    view: dict = {
        "running": running,
        "passed": passed,
        "held": held,
        "cancelled": cancelled,
    }
    if gate_label and gate_label not in pr.labels:
        # What ran without the label (a lint workflow) still shows what failed.
        return CiView(state="gated", label=gate_label, failed=real, **view)
    if held:
        return CiView(state="approval", failed=real, **view)
    if running:
        return CiView(state="running", failed=real, **view)
    if real:
        return CiView(state="failed", failed=real, **view)
    if cancelled:
        return CiView(state="failed", **view)
    if stopped:
        return CiView(state="stopped", **view)
    summary_failed = [c for c in failed if _named(c, summaries)]
    if summary_failed:
        return CiView(state="failed", failed=summary_failed, **view)
    if checks:
        return CiView(state="passed", **view)
    return CiView(state="none", **view)


def has_failing_ci(pr: PrSnapshot, profile: RepoProfile | None = None) -> bool:
    """Whether ``pr`` has real (non-gate, non-summary, non-optional) failing CI checks."""
    if profile is None:
        return bool(ci_view(pr, None).failed)
    view = ci_view(pr, profile.label_for("ci_gate"), profile.ci.start)
    if view.failed:
        return True
    return bool(profile.ci.cancelled_is_failure and view.cancelled)


class RerunTarget(BaseModel):
    run_id: int
    attempt: int | None = None
    workflow: str | None = None


class RunCiPlan(BaseModel):
    state: Literal["gated", "failed", "approval", "running", "passed", "none"]
    """``gated``: the gate label is missing. ``failed``: some runs failed and are done.
    ``approval``: GitHub holds a workflow until a maintainer approves running it.
    ``running``: checks are still going. ``passed``: every check ended well. ``none``:
    no check ran at this commit, or the newest run stopped at a gate job before the
    label came (only a new run, from a push or the label, starts it)."""
    waiting: list[str] = Field(default_factory=list)
    """The workflows waiting for approval, for ``approval``."""
    approve_url: str | None = None
    """Where on GitHub a maintainer approves them, for ``approval``."""
    approve_runs: list[int] = Field(default_factory=list)
    """The workflow runs to approve, for ``approval``."""
    label: str | None = None
    """The gate label to add, for ``gated``."""
    reruns: list[RerunTarget] = Field(default_factory=list)
    """The failed runs to run again, for ``failed``."""

    @property
    def can_run(self) -> bool:
        return self.state in ("gated", "failed", "approval")


class UnfinishedRun(BaseModel):
    """One unfinished workflow run among a PR's newest runs, separating jobs
    that actively occupy a runner (``in_progress``) from jobs queued waiting
    for one (``queued``)."""

    run_id: int
    workflow: str
    running_jobs: list[str] = Field(default_factory=list)
    """Job names currently ``in_progress`` (occupying a CI machine)."""
    queued_jobs: list[str] = Field(default_factory=list)
    """Job names currently ``queued`` (pending, waiting for a CI machine)."""

    @property
    def is_running(self) -> bool:
        return bool(self.running_jobs)

    @property
    def is_queued(self) -> bool:
        return bool(self.queued_jobs)


def unfinished_run_states(checks: list[CheckRun]) -> dict[int, UnfinishedRun]:
    """The unfinished workflow runs among ``latest_checks(checks)`` (excluding
    runs held for a maintainer's approval), keyed by run id, with each run's
    ``in_progress`` and ``queued`` jobs separated."""
    runs: dict[int, UnfinishedRun] = {}
    for c in latest_checks(checks):
        if (
            c.run_id is None
            or c.run_id <= 0
            or c.status == CheckStatus.COMPLETED
            or c.awaiting_approval
        ):
            continue
        entry = runs.get(c.run_id)
        if entry is None:
            entry = UnfinishedRun(run_id=c.run_id, workflow=c.workflow or c.name)
            runs[c.run_id] = entry
        if c.status == CheckStatus.IN_PROGRESS:
            entry.running_jobs.append(c.name)
        else:
            entry.queued_jobs.append(c.name)
    return runs


def unfinished_runs(checks: list[CheckRun]) -> dict[int, str]:
    """The workflow runs among ``checks`` that still run or wait for a runner, by run
    id, with their workflow's name: what holds CI machines. Runs GitHub holds for a
    maintainer's approval have not started and hold none."""
    return {rid: r.workflow for rid, r in unfinished_run_states(checks).items()}


def failed_ci_key(repo: str, number: int) -> str:
    """Where the store keeps a PR's most recent CI failure summary
    (``PriorCiFailure``) so the next round knows what failed previously."""
    return f"ci-failed:{repo}#{number}"


class PriorCiFailure(BaseModel):
    """Workflows and jobs that failed in a PR's previous CI round, kept across
    commits so a rerun or new run after a fix knows which runs to prioritize."""

    sha: str
    workflows: list[str] = Field(default_factory=list)
    jobs: list[str] = Field(default_factory=list)


def _excluded_names(start: CiStart | None) -> tuple[set[str], set[str], set[str]]:
    start = start or CiStart()
    return (
        {j.lower() for j in start.gate_jobs},
        {j.lower() for j in start.summary_jobs},
        {j.lower() for j in start.optional_checks},
    )


def _is_real_failure(check: CheckRun, start: CiStart | None = None) -> bool:
    if check.status != CheckStatus.COMPLETED or not check.failed:
        return False
    gates, summaries, optional = _excluded_names(start)
    return (
        not _named(check, gates)
        and not _named(check, summaries)
        and not _named(check, optional)
    )


def failed_ci_from_checks(
    pr: PrSnapshot, gate_label: str | None, start: CiStart | None = None
) -> tuple[list[str], list[str]]:
    """Sorted unique workflow names and job names of real failures at ``pr``'s
    current head (excluding gate, summary, and optional checks)."""
    view = ci_view(pr, gate_label, start)
    workflows = sorted({c.workflow for c in view.failed if c.workflow})
    jobs = sorted({c.name for c in view.failed if c.name})
    return workflows, jobs


def earlier_failed_in_checks(
    checks: list[CheckRun], start: CiStart | None = None
) -> tuple[set[str], set[str]]:
    """Lowercased workflow and job names of failed checks from earlier runs or
    attempts in ``checks`` that a newer run or attempt superseded (never the
    current ``latest_checks``)."""
    latest_ids = {id(c) for c in latest_checks(checks)}
    workflows: set[str] = set()
    jobs: set[str] = set()
    for c in checks:
        if id(c) in latest_ids or not _is_real_failure(c, start):
            continue
        if c.workflow:
            workflows.add(c.workflow.lower())
        if c.name:
            jobs.add(c.name.lower())
            jobs.add(c.name.lower().split(" / ")[-1])
    return workflows, jobs


def _prior_failed_sets(
    checks: list[CheckRun],
    prior: PriorCiFailure | None = None,
    start: CiStart | None = None,
) -> tuple[set[str], set[str]]:
    workflows, jobs = earlier_failed_in_checks(checks, start)
    if prior is not None:
        workflows.update(w.lower() for w in prior.workflows if w)
        for j in prior.jobs:
            if j:
                low = j.lower()
                jobs.add(low)
                jobs.add(low.split(" / ")[-1])
    return workflows, jobs


def _job_matches_any(name: str, names: set[str]) -> bool:
    low = name.lower()
    return low in names or low.split(" / ")[-1] in names


def pending_failed_runs(
    pr: PrSnapshot,
    prior: PriorCiFailure | None = None,
    start: CiStart | None = None,
) -> list[UnfinishedRun]:
    """Unfinished workflow runs on ``pr`` that correspond to a previously failed
    workflow or job (from an earlier run/attempt at this head or from ``prior``)
    and currently have at least one job ``queued`` waiting for a runner."""
    failed_wfs, failed_jobs = _prior_failed_sets(pr.checks, prior, start)
    if not failed_wfs and not failed_jobs:
        return []
    out = [
        run
        for run in unfinished_run_states(pr.checks).values()
        if run.is_queued
        and (
            run.workflow.lower() in failed_wfs
            or any(_job_matches_any(j, failed_jobs) for j in run.queued_jobs)
        )
    ]
    return sorted(out, key=lambda r: r.run_id)


def prioritize_run_order(
    run_ids: Sequence[int],
    checks: list[CheckRun],
    prior: PriorCiFailure | None = None,
    start: CiStart | None = None,
) -> list[int]:
    """Order ``run_ids`` with runs belonging to previously failed workflows or
    jobs first, preserving numeric order within each group."""
    failed_wfs, failed_jobs = _prior_failed_sets(checks, prior, start)
    if not failed_wfs and not failed_jobs:
        return sorted(set(run_ids))
    by_run: dict[int, list[CheckRun]] = {}
    for c in checks:
        if c.run_id is not None:
            by_run.setdefault(c.run_id, []).append(c)

    def _is_prior(rid: int) -> bool:
        for c in by_run.get(rid, []):
            if c.workflow and c.workflow.lower() in failed_wfs:
                return True
            if c.name and _job_matches_any(c.name, failed_jobs):
                return True
        return False

    return sorted(set(run_ids), key=lambda rid: (not _is_prior(rid), rid))


def rerun_targets(checks: list[CheckRun]) -> list[RerunTarget]:
    """The runs of ``checks`` to run again: each finished run with a failed or
    cancelled check, at its newest attempt."""
    by_run: dict[int, list[CheckRun]] = {}
    for check in checks:
        if check.run_id is not None:
            by_run.setdefault(check.run_id, []).append(check)
    out = []
    for run_id, group in sorted(by_run.items()):
        done = all(c.status == CheckStatus.COMPLETED for c in group)
        if done and any(c.conclusion in FAILED for c in group):
            out.append(
                RerunTarget(
                    run_id=run_id,
                    attempt=max((c.run_attempt or 1) for c in group),
                    workflow=group[0].workflow,
                )
            )
    return out


def plan_run_ci(
    pr: PrSnapshot,
    gate_label: str | None,
    start: CiStart | None = None,
    *,
    prior: PriorCiFailure | None = None,
) -> RunCiPlan:
    """What "Run CI" would do for ``pr`` now; ``gate_label`` is the label of the
    profile's ``ci_gate`` role, if it has one, and ``start`` its ``ci.start``.
    When ``prior`` names workflows or jobs that failed in the previous round,
    those runs are ordered first in ``reruns`` and ``approve_runs``."""
    view = ci_view(pr, gate_label, start)
    if view.state == "gated":
        return RunCiPlan(state="gated", label=gate_label)
    latest = latest_checks(pr.checks)
    stopped = stopped_runs(latest, start)
    reruns = [r for r in rerun_targets(latest) if r.run_id not in stopped]
    if reruns:
        order = {
            rid: idx
            for idx, rid in enumerate(
                prioritize_run_order(
                    [r.run_id for r in reruns], pr.checks, prior, start
                )
            )
        }
        reruns.sort(key=lambda r: order.get(r.run_id, r.run_id))
        return RunCiPlan(state="failed", reruns=reruns)
    if view.state == "approval":
        approve_ids = prioritize_run_order(
            [c.run_id for c in view.held if c.run_id], pr.checks, prior, start
        )
        return RunCiPlan(
            state="approval",
            waiting=sorted({c.workflow or c.name for c in view.held}),
            approve_url=next((c.details_url for c in view.held if c.details_url), None)
            or f"{pr.url}/checks",
            approve_runs=approve_ids,
        )
    if view.state == "running":
        return RunCiPlan(state="running")
    if view.state == "passed":
        return RunCiPlan(state="passed")
    return RunCiPlan(state="none")


# -- automatic approval of held fork workflows -----------------------------------------

KNOWN_CONTRIBUTOR_ASSOCIATIONS = frozenset(
    {"OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"}
)
"""Forge ``author_association`` values for established contributors; excludes
first-time and unknown contributors (``FIRST_TIME_CONTRIBUTOR``, ``FIRST_TIMER``,
``MANNEQUIN``, ``NONE``)."""


def touches_workflow_files(paths: Sequence[str]) -> bool:
    """Whether any changed path modifies GitHub Actions workflows or composite
    actions (``.github/workflows/`` or ``.github/actions/``)."""
    for raw in paths:
        norm = raw.lstrip("/").lower()
        if norm.startswith((".github/workflows/", ".github/actions/")) or norm in (
            ".github/workflows",
            ".github/actions",
        ):
            return True
    return False


def head_approved_by_review(
    pr: PrSnapshot, reviewer_permissions: dict[str, Permission]
) -> bool:
    """Whether a human reviewer with at least ``write`` permission has an active
    ``APPROVED`` review on ``pr.head_sha`` (not superseded by a later
    ``CHANGES_REQUESTED`` or ``DISMISSED`` review from the same reviewer)."""
    latest: dict[str, tuple[object, ReviewEventState, str | None]] = {}
    for r in pr.reviews:
        if r.state in (ReviewEventState.PENDING, ReviewEventState.COMMENTED):
            continue
        prev = latest.get(r.author)
        if prev is None or (
            r.submitted_at is not None
            and (prev[0] is None or r.submitted_at >= prev[0])  # type: ignore[operator]
        ):
            latest[r.author] = (r.submitted_at, r.state, r.commit_sha)
    for author, (_, state, sha) in latest.items():
        if (
            state == ReviewEventState.APPROVED
            and not author.lower().endswith("[bot]")
            and same_commit(sha, pr.head_sha)
            and reviewer_permissions.get(author, Permission.NONE).at_least(
                Permission.WRITE
            )
        ):
            return True
    return False


class AutoApproveFacts(BaseModel):
    """Verified facts used to judge whether held fork workflow runs on a PR may
    be approved automatically under ``ci.start.auto_approve``."""

    author_is_team: bool = False
    scheduled: bool = False
    pr_approved_once: bool = False
    """A maintainer previously approved held CI on this PR manually (executed
    ``ci.approve_run`` with ``auto=False``) or manually armed it."""
    head_approved: bool = False
    """A maintainer approved this exact head commit (active write-access
    ``APPROVED`` review at ``head_sha``), manually approved CI at this head,
    pushed this head via ``pr.fix``, or manually armed it at this head."""


class AutoApproveDecision(BaseModel):
    allowed: bool
    reason: str = ""
    matched: str | None = None


def evaluate_ci_auto_approve(
    pr: PrSnapshot, config: CiAutoApprove, facts: AutoApproveFacts
) -> AutoApproveDecision:
    """Decide whether ``pr``'s held workflow runs may be approved automatically
    under ``config`` and verified ``facts``."""
    if not config.enabled:
        return AutoApproveDecision(
            allowed=False, reason="ci.start.auto_approve is disabled"
        )
    if not config.by:
        return AutoApproveDecision(
            allowed=False, reason="ci.start.auto_approve.by is not set"
        )
    if not config.when:
        return AutoApproveDecision(
            allowed=False, reason="ci.start.auto_approve.when names no conditions"
        )
    if config.scheduled_only and not facts.scheduled:
        return AutoApproveDecision(
            allowed=False, reason="PR is not in the merge schedule"
        )
    if not config.allow_workflow_changes and touches_workflow_files(pr.paths):
        return AutoApproveDecision(
            allowed=False,
            reason="PR modifies .github/workflows/ or .github/actions/; manual approval required",
        )
    for condition in config.when:
        if condition == "known_contributor" and (
            facts.author_is_team
            or pr.author_association.upper() in KNOWN_CONTRIBUTOR_ASSOCIATIONS
        ):
            who = (
                "team member" if facts.author_is_team else pr.author_association.lower()
            )
            return AutoApproveDecision(
                allowed=True,
                matched="known_contributor",
                reason=f"author {pr.author} is a known contributor ({who})",
            )
        if condition == "head_approved" and facts.head_approved:
            return AutoApproveDecision(
                allowed=True,
                matched="head_approved",
                reason=f"head {pr.head_sha[:7]} was approved by a maintainer",
            )
        if condition == "pr_approved_once" and facts.pr_approved_once:
            return AutoApproveDecision(
                allowed=True,
                matched="pr_approved_once",
                reason=f"PR #{pr.number} was previously approved by a maintainer",
            )
    return AutoApproveDecision(
        allowed=False,
        reason="none of the configured ci.start.auto_approve conditions hold",
    )


# -- failed-CI runner priority and preemption ------------------------------------------


class PreemptCandidate(BaseModel):
    """One open PR's CI and scheduling state for failed-CI preemption planning."""

    pr: PrSnapshot
    scheduled: bool = False
    active_turn: bool = False
    position: float | None = None
    pending_failed: list[UnfinishedRun] = Field(default_factory=list)
    """Previously failed runs on this PR that are currently queued waiting for
    a runner."""
    unfinished: dict[int, UnfinishedRun] = Field(default_factory=dict)
    """All unfinished workflow runs on this PR (running or queued)."""

    @property
    def has_running(self) -> bool:
        return any(r.is_running for r in self.unfinished.values())


class PreemptTarget(BaseModel):
    """Another PR whose unfinished workflow runs should be cancelled so
    ``for_pr``'s pending previously-failed CI gets runners."""

    pr: PrSnapshot
    run_ids: list[int]
    workflows: list[str]
    for_pr: int
    for_workflows: list[str]
    reason: str


def priority_eligible(
    pr: PrSnapshot,
    scheduled: bool,
    config: CiPriority,
    gate_label: str | None = None,
) -> bool:
    """Whether ``pr`` is eligible for failed-CI runner priority under ``config``."""
    if not config.enabled:
        return False
    if config.scope == "scheduled":
        return scheduled
    if config.scope == "labeled":
        if scheduled:
            return True
        labels = (
            set(config.labels)
            if config.labels
            else ({gate_label} if gate_label else set())
        )
        return bool(labels & set(pr.labels))
    return True


def _priority_key(candidate: PreemptCandidate) -> tuple[int, float, int]:
    """Lower tuple means higher priority. Deterministic tie-breaking by PR
    number prevents two eligible PRs from cancelling each other."""
    tier = 0 if candidate.active_turn else (1 if candidate.scheduled else 2)
    pos = candidate.position if candidate.position is not None else float("inf")
    return (tier, pos, candidate.pr.number)


def plan_ci_preemption(
    subject: PreemptCandidate,
    others: Sequence[PreemptCandidate],
    config: CiPriority,
    gate_label: str | None = None,
) -> list[PreemptTarget]:
    """Decide which other PRs' unfinished runs to cancel so ``subject``'s
    pending previously-failed CI runs can obtain runners.

    Returns an empty list when ``config`` is disabled, ``subject`` is not
    eligible under ``config.scope``, ``subject`` has no previously failed run
    currently ``queued`` waiting for a runner, or no other PR is currently
    occupying a CI machine (``in_progress``). Never cancels a PR holding a
    higher-or-equal priority merge turn or priority retry.
    """
    if not priority_eligible(subject.pr, subject.scheduled, config, gate_label):
        return []
    if not subject.pending_failed:
        return []
    peers = [o for o in others if o.pr.number != subject.pr.number and o.unfinished]
    if not any(o.has_running for o in peers):
        return []
    for_workflows = sorted({r.workflow for r in subject.pending_failed})
    wf_text = ", ".join(for_workflows)
    subject_key = _priority_key(subject)
    targets: list[PreemptTarget] = []
    for other in sorted(peers, key=lambda o: o.pr.number):
        if other.scheduled and not config.preempt_scheduled:
            continue
        other_key = _priority_key(other)
        if other.active_turn and subject_key >= other_key:
            continue
        if other.pending_failed and subject_key >= other_key:
            continue
        run_ids = sorted(other.unfinished)
        workflows = sorted({r.workflow for r in other.unfinished.values()})
        state_desc = "running" if other.has_running else "queued"
        targets.append(
            PreemptTarget(
                pr=other.pr,
                run_ids=run_ids,
                workflows=workflows,
                for_pr=subject.pr.number,
                for_workflows=for_workflows,
                reason=(
                    f"yielding CI runners ({state_desc}) to #{subject.pr.number}'s "
                    f"pending previously failed CI ({wf_text})"
                ),
            )
        )
    return targets


class ServicePrCi(BaseModel):
    """CI verdict on a self-improvement PR's head commit, from its newest runs."""

    status: CiVerdict
    """``passed`` when every check succeeded (or was neutral/skipped) and at least
    one succeeded; ``failed`` when any failed; ``pending`` while any still runs;
    ``unknown`` when no checks reported or a newest check was cancelled/stale."""
    failed: list[str] = Field(default_factory=list)
    running: list[str] = Field(default_factory=list)
    passed: int = 0
    total: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "passed"


def service_pr_ci(pr: PrSnapshot) -> ServicePrCi:
    """Evaluate ``pr``'s newest head-commit checks for merging a self-improvement PR."""
    checks = latest_checks(pr.checks)
    verdict = ci_verdict(checks)
    failed = [c.name for c in checks if c.conclusion in FAILED_CONCLUSIONS]
    running = [
        c.name
        for c in checks
        if c.status != CheckStatus.COMPLETED and c.conclusion not in FAILED_CONCLUSIONS
    ]
    passed = sum(
        1
        for c in checks
        if c.status == CheckStatus.COMPLETED
        and c.conclusion
        in (CheckConclusion.SUCCESS, CheckConclusion.NEUTRAL, CheckConclusion.SKIPPED)
    )
    return ServicePrCi(
        status=verdict,
        failed=failed,
        running=running,
        passed=passed,
        total=len(checks),
    )


def service_pr_merge_blocker(pr: PrSnapshot) -> str | None:
    """Why ``pr`` on ``code_repo`` cannot be merged yet, or ``None`` when it can:
    refuses merge conflicts and any head commit whose latest CI checks have not
    passed."""
    if pr.mergeable == Mergeable.CONFLICTING:
        return (
            f"{pr.repo}#{pr.number} conflicts with {pr.base_ref}; "
            f"resolve conflicts with {pr.base_ref} first"
        )
    ci = service_pr_ci(pr)
    if ci.ok:
        return None
    if ci.status == "failed":
        names = ", ".join(ci.failed[:5])
        detail = f" ({names})" if names else ""
        return (
            f"{pr.repo}#{pr.number} has failing CI checks{detail}; "
            "wait for CI to pass first"
        )
    if ci.status == "pending":
        names = ", ".join(ci.running[:5])
        detail = f" ({names})" if names else ""
        return (
            f"{pr.repo}#{pr.number} still has CI checks running{detail}; "
            "wait for CI to pass first"
        )
    if ci.total == 0:
        return (
            f"{pr.repo}#{pr.number} has no CI checks reported at {pr.head_sha[:7]} yet; "
            "wait for CI to pass first"
        )
    return (
        f"{pr.repo}#{pr.number} does not have passing CI checks yet; "
        "wait for CI to pass first"
    )
