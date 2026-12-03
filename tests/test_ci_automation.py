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

"""CI automation tests: configurable automatic approval of held fork PR
workflow runs (``ci.start.auto_approve``) and failed-CI runner priority with
preemption (``ci.priority``)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.actions import (
    ActionKind,
    ActionStatus,
    ApproveRunsPayload,
    make_action,
)
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.merge_gate import MergeArm
from auto_maintainer.domain.merge_schedule import ScheduleState, state_key
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.profile import CiAutoApprove, CiPriority, CiStart
from auto_maintainer.domain.records import ActionRecord
from auto_maintainer.domain.run_ci import (
    AutoApproveFacts,
    PreemptCandidate,
    PriorCiFailure,
    evaluate_ci_auto_approve,
    failed_ci_key,
    head_approved_by_review,
    pending_failed_runs,
    plan_ci_preemption,
    plan_run_ci,
    unfinished_run_states,
    unfinished_runs,
)
from auto_maintainer.domain.settings import UserToken
from auto_maintainer.domain.snapshot import (
    CheckConclusion,
    CheckRun,
    CheckStatus,
    Commit,
    PrFile,
    Review,
    ReviewEventState,
)
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

REPO = "acme/widget"
T0 = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
T1 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)


def _check(
    cid: int,
    name: str,
    status: CheckStatus,
    conclusion: CheckConclusion | None = None,
    *,
    run_id: int = 100,
    workflow: str = "CI Test",
    attempt: int = 1,
) -> CheckRun:
    return CheckRun(
        id=cid,
        name=name,
        workflow=workflow,
        status=status,
        conclusion=conclusion,
        run_id=run_id,
        run_attempt=attempt,
    )


def _held(cid: int, run_id: int, workflow: str = "CI Test") -> CheckRun:
    return _check(
        cid,
        workflow,
        CheckStatus.QUEUED,
        CheckConclusion.ACTION_REQUIRED,
        run_id=run_id,
        workflow=workflow,
    )


# -- unit tests: running vs queued, prior failures, ordering ---------------------------


def test_unfinished_run_states_distinguishes_running_and_queued() -> None:
    checks = [
        # Superseded earlier run of CI Test should be ignored.
        _check(1, "unit", CheckStatus.IN_PROGRESS, run_id=100, workflow="CI Test"),
        # Newest run of CI Test has one running job, one queued job, one completed job.
        _check(2, "unit", CheckStatus.IN_PROGRESS, run_id=101, workflow="CI Test"),
        _check(3, "e2e-gpu", CheckStatus.QUEUED, run_id=101, workflow="CI Test"),
        _check(
            4,
            "lint",
            CheckStatus.COMPLETED,
            CheckConclusion.SUCCESS,
            run_id=101,
            workflow="CI Test",
        ),
        # Held workflow has not started and holds no machine.
        _held(5, 102, workflow="Docs"),
        # Purely queued workflow.
        _check(6, "build", CheckStatus.QUEUED, run_id=103, workflow="Build"),
    ]
    states = unfinished_run_states(checks)
    assert sorted(states) == [101, 103]
    assert states[101].is_running and states[101].is_queued
    assert states[101].running_jobs == ["unit"]
    assert states[101].queued_jobs == ["e2e-gpu"]
    assert not states[103].is_running and states[103].is_queued
    assert states[103].queued_jobs == ["build"]
    assert unfinished_runs(checks) == {101: "CI Test", 103: "Build"}


def test_pending_failed_runs_matches_prior_commit_and_same_head_failures() -> None:
    start = CiStart(gate_jobs=["check-changes"], summary_jobs=["ci-test-finish"])
    prior = PriorCiFailure(sha="a" * 40, workflows=["CI Test"], jobs=["e2e-gpu"])

    # New commit: previously failed workflow is queued -> matched.
    pr_queued = make_pr(
        sha="b" * 40,
        checks=[
            _check(10, "e2e-gpu", CheckStatus.QUEUED, run_id=201, workflow="CI Test"),
            _check(11, "lint", CheckStatus.QUEUED, run_id=202, workflow="Lint"),
        ],
    )
    pending = pending_failed_runs(pr_queued, prior, start)
    assert [r.run_id for r in pending] == [201]

    # Once all jobs of the failed workflow are IN_PROGRESS, it is no longer pending.
    pr_running = make_pr(
        sha="b" * 40,
        checks=[
            _check(
                10, "e2e-gpu", CheckStatus.IN_PROGRESS, run_id=201, workflow="CI Test"
            ),
        ],
    )
    assert pending_failed_runs(pr_running, prior, start) == []

    # Same-head rerun without PriorCiFailure: earlier attempt failed, attempt 2 queued.
    pr_rerun = make_pr(
        sha="a" * 40,
        checks=[
            _check(
                1,
                "e2e-gpu",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=300,
                workflow="CI Test",
                attempt=1,
            ),
            _check(
                2,
                "e2e-gpu",
                CheckStatus.QUEUED,
                run_id=300,
                workflow="CI Test",
                attempt=2,
            ),
        ],
    )
    assert [r.run_id for r in pending_failed_runs(pr_rerun, None, start)] == [300]

    # Gate jobs that failed earlier do not count as real failures.
    pr_gate = make_pr(
        sha="a" * 40,
        checks=[
            _check(
                1,
                "check-changes",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=400,
                workflow="CI Test",
            ),
            _check(2, "unit", CheckStatus.QUEUED, run_id=401, workflow="CI Test"),
        ],
    )
    assert pending_failed_runs(pr_gate, None, start) == []


def test_plan_run_ci_orders_previously_failed_runs_first() -> None:
    prior = PriorCiFailure(sha="a" * 40, workflows=["CI Test"], jobs=["e2e"])
    pr_held = make_pr(
        labels=["run-ci"],
        checks=[
            _held(1, 10, workflow="Docs"),
            _held(2, 20, workflow="CI Test"),
        ],
    )
    plan = plan_run_ci(pr_held, "run-ci", prior=prior)
    assert plan.state == "approval"
    assert plan.approve_runs == [20, 10]

    pr_failed = make_pr(
        labels=["run-ci"],
        checks=[
            _check(
                1,
                "docs",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=10,
                workflow="Docs",
            ),
            _check(
                2,
                "e2e",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=20,
                workflow="CI Test",
            ),
        ],
    )
    plan_f = plan_run_ci(pr_failed, "run-ci", prior=prior)
    assert plan_f.state == "failed"
    assert [r.run_id for r in plan_f.reruns] == [20, 10]


# -- unit tests: auto-approve conditions & security boundaries -------------------------


def test_evaluate_ci_auto_approve_conditions_and_guards() -> None:
    pr = make_pr(
        author="contrib",
        author_association="FIRST_TIME_CONTRIBUTOR",
        files=[PrFile(path="src/app.py")],
    )

    # Disabled by default.
    assert not evaluate_ci_auto_approve(pr, CiAutoApprove(), AutoApproveFacts()).allowed

    # Enabled with missing approver or empty conditions is fail-closed.
    assert not evaluate_ci_auto_approve(
        pr,
        CiAutoApprove(enabled=True, by=None, when=["pr_approved_once"]),
        AutoApproveFacts(pr_approved_once=True),
    ).allowed
    assert not evaluate_ci_auto_approve(
        pr,
        CiAutoApprove(enabled=True, by="maria", when=[]),
        AutoApproveFacts(
            pr_approved_once=True, head_approved=True, author_is_team=True
        ),
    ).allowed

    # known_contributor rejects FIRST_TIME_CONTRIBUTOR / NONE, accepts CONTRIBUTOR / team.
    cfg_known = CiAutoApprove(enabled=True, by="maria", when=["known_contributor"])
    assert not evaluate_ci_auto_approve(pr, cfg_known, AutoApproveFacts()).allowed
    pr_contrib = pr.model_copy(update={"author_association": "CONTRIBUTOR"})
    d = evaluate_ci_auto_approve(pr_contrib, cfg_known, AutoApproveFacts())
    assert d.allowed and d.matched == "known_contributor"
    d_team = evaluate_ci_auto_approve(
        pr, cfg_known, AutoApproveFacts(author_is_team=True)
    )
    assert d_team.allowed and d_team.matched == "known_contributor"

    # pr_approved_once and head_approved.
    cfg_once = CiAutoApprove(enabled=True, by="maria", when=["pr_approved_once"])
    assert not evaluate_ci_auto_approve(pr, cfg_once, AutoApproveFacts()).allowed
    d_once = evaluate_ci_auto_approve(
        pr, cfg_once, AutoApproveFacts(pr_approved_once=True)
    )
    assert d_once.allowed and d_once.matched == "pr_approved_once"

    cfg_head = CiAutoApprove(enabled=True, by="maria", when=["head_approved"])
    assert not evaluate_ci_auto_approve(
        pr, cfg_head, AutoApproveFacts(pr_approved_once=True)
    ).allowed
    d_head = evaluate_ci_auto_approve(
        pr, cfg_head, AutoApproveFacts(head_approved=True)
    )
    assert d_head.allowed and d_head.matched == "head_approved"

    # scheduled_only blocks unscheduled PRs.
    cfg_sched = CiAutoApprove(
        enabled=True, by="maria", when=["pr_approved_once"], scheduled_only=True
    )
    assert not evaluate_ci_auto_approve(
        pr, cfg_sched, AutoApproveFacts(pr_approved_once=True, scheduled=False)
    ).allowed
    assert evaluate_ci_auto_approve(
        pr, cfg_sched, AutoApproveFacts(pr_approved_once=True, scheduled=True)
    ).allowed

    # Modifying .github/workflows/ or .github/actions/ blocks auto-approval by default.
    for wf_path in (".github/workflows/ci.yml", ".github/actions/setup/action.yml"):
        pr_wf = pr_contrib.model_copy(update={"files": [PrFile(path=wf_path)]})
        blocked = evaluate_ci_auto_approve(
            pr_wf,
            CiAutoApprove(
                enabled=True,
                by="maria",
                when=["known_contributor", "pr_approved_once", "head_approved"],
            ),
            AutoApproveFacts(
                author_is_team=True, pr_approved_once=True, head_approved=True
            ),
        )
        assert not blocked.allowed and ".github/workflows" in blocked.reason
        allowed_opt_in = evaluate_ci_auto_approve(
            pr_wf,
            CiAutoApprove(
                enabled=True,
                by="maria",
                when=["head_approved"],
                allow_workflow_changes=True,
            ),
            AutoApproveFacts(head_approved=True),
        )
        assert allowed_opt_in.allowed


def test_head_approved_by_review_checks_commit_role_and_latest_state() -> None:
    sha = "a" * 40
    old_sha = "0" * 40
    pr = make_pr(
        sha=sha,
        reviews=[
            Review(
                id=1,
                author="bob",
                state=ReviewEventState.APPROVED,
                commit_sha=sha,
                submitted_at=T0,
            ),
        ],
    )
    assert head_approved_by_review(pr, {"bob": Permission.WRITE})
    assert not head_approved_by_review(pr, {"bob": Permission.READ})

    # Bot approvals never count.
    pr_bot = pr.model_copy(
        update={
            "reviews": [
                Review(
                    id=2,
                    author="helper[bot]",
                    state=ReviewEventState.APPROVED,
                    commit_sha=sha,
                    submitted_at=T0,
                )
            ]
        }
    )
    assert not head_approved_by_review(pr_bot, {"helper[bot]": Permission.ADMIN})

    # Approval on an older commit does not approve the new head.
    pr_stale = pr.model_copy(
        update={
            "reviews": [
                Review(
                    id=3,
                    author="bob",
                    state=ReviewEventState.APPROVED,
                    commit_sha=old_sha,
                    submitted_at=T0,
                )
            ]
        }
    )
    assert not head_approved_by_review(pr_stale, {"bob": Permission.WRITE})

    # A later CHANGES_REQUESTED supersedes the approval.
    pr_revoked = pr.model_copy(
        update={
            "reviews": [
                Review(
                    id=1,
                    author="bob",
                    state=ReviewEventState.APPROVED,
                    commit_sha=sha,
                    submitted_at=T0,
                ),
                Review(
                    id=4,
                    author="bob",
                    state=ReviewEventState.CHANGES_REQUESTED,
                    commit_sha=sha,
                    submitted_at=T1,
                ),
            ]
        }
    )
    assert not head_approved_by_review(pr_revoked, {"bob": Permission.WRITE})


# -- unit tests: failed-CI preemption rules --------------------------------------------


def _candidate(
    number: int,
    *,
    checks: list[CheckRun],
    labels: list[str] | None = None,
    scheduled: bool = False,
    active_turn: bool = False,
    position: float | None = None,
    prior: PriorCiFailure | None = None,
) -> PreemptCandidate:
    pr = make_pr(number=number, labels=labels or [], checks=checks)
    return PreemptCandidate(
        pr=pr,
        scheduled=scheduled,
        active_turn=active_turn,
        position=position,
        pending_failed=pending_failed_runs(pr, prior),
        unfinished=unfinished_run_states(pr.checks),
    )


def test_plan_ci_preemption_scope_running_check_and_no_ping_pong() -> None:
    prior = PriorCiFailure(sha="a" * 40, workflows=["CI Test"], jobs=["e2e"])
    subject_sched = _candidate(
        42,
        checks=[_check(1, "e2e", CheckStatus.QUEUED, run_id=420, workflow="CI Test")],
        labels=["run-ci"],
        scheduled=True,
        active_turn=True,
        position=1.0,
        prior=prior,
    )
    other_running = _candidate(
        99,
        checks=[
            _check(2, "e2e", CheckStatus.IN_PROGRESS, run_id=990, workflow="CI Test")
        ],
    )
    other_queued = _candidate(
        98,
        checks=[_check(3, "e2e", CheckStatus.QUEUED, run_id=980, workflow="CI Test")],
    )

    # Disabled -> no preemption.
    assert plan_ci_preemption(subject_sched, [other_running], CiPriority()) == []

    # Default scope="scheduled": scheduled PR preempts unscheduled running & queued peers.
    cfg = CiPriority(enabled=True)
    targets = plan_ci_preemption(subject_sched, [other_running, other_queued], cfg)
    assert [(t.pr.number, t.run_ids) for t in targets] == [(98, [980]), (99, [990])]

    # When NO other PR is occupying a machine (only queued), do not cancel.
    assert plan_ci_preemption(subject_sched, [other_queued], cfg) == []

    # When subject's failed CI is already IN_PROGRESS (not pending), do not cancel.
    subject_running = _candidate(
        42,
        checks=[
            _check(1, "e2e", CheckStatus.IN_PROGRESS, run_id=420, workflow="CI Test")
        ],
        scheduled=True,
        active_turn=True,
        prior=prior,
    )
    assert plan_ci_preemption(subject_running, [other_running], cfg) == []

    # Unscheduled PR cannot preempt under default scope="scheduled",
    # CAN preempt under scope="labeled" (using ci_gate label) or scope="all".
    subject_unsched = _candidate(
        42,
        checks=[_check(1, "e2e", CheckStatus.QUEUED, run_id=420, workflow="CI Test")],
        labels=["run-ci"],
        scheduled=False,
        prior=prior,
    )
    assert plan_ci_preemption(subject_unsched, [other_running], cfg, "run-ci") == []
    assert (
        len(
            plan_ci_preemption(
                subject_unsched,
                [other_running],
                CiPriority(enabled=True, scope="labeled"),
                "run-ci",
            )
        )
        == 1
    )
    assert (
        plan_ci_preemption(
            subject_unsched,
            [other_running],
            CiPriority(enabled=True, scope="labeled", labels=["priority-ci"]),
            "run-ci",
        )
        == []
    )
    assert (
        len(
            plan_ci_preemption(
                subject_unsched,
                [other_running],
                CiPriority(enabled=True, scope="all"),
            )
        )
        == 1
    )

    # Conservative default preempt_scheduled=False spares other scheduled PRs.
    other_sched = _candidate(
        43,
        checks=[
            _check(4, "e2e", CheckStatus.IN_PROGRESS, run_id=430, workflow="CI Test")
        ],
        scheduled=True,
        position=2.0,
    )
    assert plan_ci_preemption(subject_sched, [other_sched], cfg) == []
    # With preempt_scheduled=True, higher-priority scheduled PR preempts lower-priority one.
    cfg_preempt_sched = CiPriority(enabled=True, preempt_scheduled=True)
    assert [
        t.pr.number
        for t in plan_ci_preemption(subject_sched, [other_sched], cfg_preempt_sched)
    ] == [43]

    # Lower-priority PR NEVER preempts an active merge turn of higher priority,
    # and two eligible PRs with pending_failed do not ping-pong.
    peer_higher = _candidate(
        10,
        checks=[
            _check(10, "e2e", CheckStatus.QUEUED, run_id=1000, workflow="CI Test"),
            _check(
                11, "unit", CheckStatus.IN_PROGRESS, run_id=1000, workflow="CI Test"
            ),
        ],
        labels=["run-ci"],
        scheduled=True,
        active_turn=True,
        position=0.5,
        prior=prior,
    )
    peer_lower = _candidate(
        20,
        checks=[
            _check(20, "e2e", CheckStatus.QUEUED, run_id=2000, workflow="CI Test"),
            _check(
                21, "unit", CheckStatus.IN_PROGRESS, run_id=2000, workflow="CI Test"
            ),
        ],
        labels=["run-ci"],
        scheduled=True,
        active_turn=True,
        position=2.0,
        prior=prior,
    )
    assert [
        t.pr.number
        for t in plan_ci_preemption(peer_higher, [peer_lower], cfg_preempt_sched)
    ] == [20]
    assert plan_ci_preemption(peer_lower, [peer_higher], cfg_preempt_sched) == []


# -- end-to-end flow tests: automatic held-run approval --------------------------------


async def test_auto_approve_held_runs_after_fix_pr_merged_on_unscheduled_pr(
    tmp_path: Path,
) -> None:
    """First-time contributor PR is NOT auto-approved on its first held run.
    After a maintainer approves it once manually, a subsequent commit (e.g., a
    fix PR merged into the branch) has its held run auto-approved as ``by``,
    with a full audit trail."""
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "ci": {
                "start": {
                    "auto_approve": {
                        "enabled": True,
                        "by": "maria",
                        "when": ["pr_approved_once"],
                    }
                }
            },
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        pr1 = make_pr(
            number=42,
            author="newcomer",
            author_association="FIRST_TIME_CONTRIBUTOR",
            sha="a" * 40,
            head_repo="newcomer/widget",
            labels=["run-ci"],
            files=[PrFile(path="src/fix.py")],
            checks=[_held(1, 100, workflow="CI Test")],
        )
        h.forge.put_pr(pr1)
        await h.poll()
        # Untouched first-time PR must NOT be auto-approved.
        assert h.forge.writes_of("approve_workflow_run") == []

        # Maria manually approves run 100 on commit a*40.
        manual = make_action(
            ActionKind.CI_APPROVE_RUN,
            REPO,
            ApproveRunsPayload(run_ids=[100], workflows=["CI Test"]),
            number=42,
            head_sha="a" * 40,
            discriminator="manual:100",
            draft_for="maria",
        )
        await h.store.add_action(
            ActionRecord(
                action=manual,
                status=ActionStatus.EXECUTED,
                approver="maria",
                post_as="maria",
            )
        )

        # Fix PR is merged into #42 -> new head b*40 with held workflow run 101.
        pr2 = pr1.model_copy(
            update={
                "head_sha": "b" * 40,
                "commits": [
                    *pr1.commits,
                    Commit(sha="b" * 40, message="Merge pull request #55 from fix"),
                ],
                "checks": [_held(2, 101, workflow="CI Test")],
            }
        )
        h.forge.put_pr(pr2)
        await h.poll()

        assert h.forge.writes_of("approve_workflow_run") == [
            {"repo": REPO, "run_id": 101, "by": "maria"}
        ]
        executed = [
            r
            for r in await h.store.list_actions(
                repo=REPO, number=42, kinds=[ActionKind.CI_APPROVE_RUN]
            )
            if r.action.payload.get("auto")
        ]
        assert len(executed) == 1
        assert executed[0].status == ActionStatus.EXECUTED
        assert executed[0].post_as == "maria"
        assert executed[0].external_ref.get("auto") is True
        assert "previously approved" in str(executed[0].external_ref.get("reason"))
        audit = await h.store.list_audit(repo=REPO)
        assert any(
            a.action_id == executed[0].action.id
            and a.kind == "execution"
            and a.actor == "maria"
            for a in audit
        )
    finally:
        await h.close()


async def test_auto_approve_held_run_triggered_by_checks_updated_at_same_head(
    tmp_path: Path,
) -> None:
    """When GitHub creates the held workflow run on a poll AFTER PR_SYNCHRONIZED
    (same head SHA), poller emits CHECKS_UPDATED and auto-approval still fires."""
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "ci": {
                "start": {
                    "auto_approve": {
                        "enabled": True,
                        "by": "maria",
                        "when": ["known_contributor"],
                    }
                }
            },
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        pr = make_pr(
            number=42,
            author="regular",
            author_association="CONTRIBUTOR",
            sha="a" * 40,
            labels=["run-ci"],
            files=[PrFile(path="src/lib.py")],
            checks=[],
        )
        h.forge.put_pr(pr)
        await h.poll()
        assert h.forge.writes_of("approve_workflow_run") == []

        # Next poll at the same head SHA sees the held workflow appear.
        h.forge.put_pr(
            pr.model_copy(update={"checks": [_held(10, 500, workflow="CI Test")]})
        )
        events = await h.poll()
        assert EventKind.CHECKS_UPDATED in [e.kind for e in events]
        assert h.forge.writes_of("approve_workflow_run") == [
            {"repo": REPO, "run_id": 500, "by": "maria"}
        ]
    finally:
        await h.close()


async def test_auto_approve_security_boundaries_end_to_end(tmp_path: Path) -> None:
    """Verify every security boundary on ci.start.auto_approve:
    1. .github/workflows/ edits stay manual.
    2. Signing out or losing maintainer permission blocks auto-approval.
    3. policy.ci.approve_run=propose stops at a proposal card.
    4. dev_mode and standby shadow instead of executing.
    5. Another maintainer cannot delegate maria's token in the memory gate."""
    from auto_maintainer.domain.memory import profile_path
    from auto_maintainer.profiles.layers import parse_yaml

    h = await Harness.create(
        tmp_path / "main",
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "ci": {
                "start": {
                    "auto_approve": {
                        "enabled": True,
                        "by": "maria",
                        "when": ["known_contributor"],
                    }
                }
            },
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        # 1. Workflow file edit is refused even for a known contributor.
        pr_wf = make_pr(
            number=50,
            author="regular",
            author_association="CONTRIBUTOR",
            labels=["run-ci"],
            files=[PrFile(path=".github/workflows/ci.yml")],
            checks=[_held(1, 501, workflow="CI Test")],
        )
        h.forge.put_pr(pr_wf)
        await h.poll()
        assert h.forge.writes_of("approve_workflow_run") == []

        # 2. Signed-out maintainer blocks auto-approval.
        await h.service.a.user_tokens.delete("maria")
        pr_ok = make_pr(
            number=51,
            author="regular",
            author_association="CONTRIBUTOR",
            labels=["run-ci"],
            files=[PrFile(path="src/x.py")],
            checks=[_held(2, 502, workflow="CI Test")],
        )
        h.forge.put_pr(pr_ok)
        await h.poll()
        assert h.forge.writes_of("approve_workflow_run") == []

        # 5. Another maintainer (walt) cannot merge a profile change setting
        # ci.start.auto_approve.by = maria without maria's own approval.
        h.forge.set_permission(REPO, "walt", Permission.ADMIN)
        layer = parse_yaml(
            await h.memory.read_text(profile_path(REPO)) or "", "settings"
        )
        layer["ci"]["start"]["auto_approve"]["when"] = [
            "known_contributor",
            "pr_approved_once",
        ]
        _, change = await h.service.profiles.propose_memory_layer(
            REPO, layer, "walt", "widen auto_approve as maria"
        )
        change.approvals = {REPO: ["walt"]}
        await h.store.save_memory_change(change)
        await h.service.submit_memory_change(change)
        stored = await h.store.get_memory_change(change.id)
        assert stored is not None and stored.state == "open", (
            "walt cannot delegate maria's token without maria's approval"
        )
        # Once maria approves too, it merges.
        stored.approvals[REPO].append("maria")
        await h.store.save_memory_change(stored)
        await h.service.actuator.merge_memory(stored.id)
        merged = await h.store.get_memory_change(stored.id)
        assert merged is not None and merged.state == "merged"
    finally:
        await h.close()

    # 3. policy.ci.approve_run=propose leaves a pending proposal instead of executing.
    h_prop = await Harness.create(
        tmp_path / "propose",
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "policy": {"ci.approve_run": {"level": "propose"}},
            "ci": {
                "start": {
                    "auto_approve": {
                        "enabled": True,
                        "by": "maria",
                        "when": ["known_contributor"],
                    }
                }
            },
        },
    )
    try:
        await h_prop.service.a.user_tokens.set("maria", UserToken(token="m"))
        h_prop.forge.put_pr(
            make_pr(
                number=60,
                author="regular",
                author_association="CONTRIBUTOR",
                labels=["run-ci"],
                files=[PrFile(path="src/x.py")],
                checks=[_held(1, 601, workflow="CI Test")],
            )
        )
        await h_prop.poll()
        assert h_prop.forge.writes_of("approve_workflow_run") == []
        cards = await h_prop.store.list_actions(
            repo=REPO, number=60, kinds=[ActionKind.CI_APPROVE_RUN]
        )
        assert len(cards) == 1 and cards[0].status == ActionStatus.PROPOSED
    finally:
        await h_prop.close()

    # 4. dev_mode and standby never execute approve_workflow_run.
    for kw in ({"dev_mode": True}, {"standby": True}):
        sub = "dev" if kw.get("dev_mode") else "standby"
        h_safe = await Harness.create(
            tmp_path / sub,
            layer={
                "labels": {"roles": {"ci_gate": "run-ci"}},
                "ci": {
                    "start": {
                        "auto_approve": {
                            "enabled": True,
                            "by": "maria",
                            "when": ["known_contributor"],
                        }
                    }
                },
            },
            **kw,
        )
        try:
            await h_safe.service.a.user_tokens.set("maria", UserToken(token="m"))
            h_safe.forge.put_pr(
                make_pr(
                    number=61,
                    author="regular",
                    author_association="CONTRIBUTOR",
                    labels=["run-ci"],
                    files=[PrFile(path="src/x.py")],
                    checks=[_held(1, 611, workflow="CI Test")],
                )
            )
            await h_safe.poll()
            assert h_safe.forge.writes_of("approve_workflow_run") == []
        finally:
            await h_safe.close()


async def test_auto_approve_on_scheduled_unseen_pr_keeps_arm_unseen(
    tmp_path: Path,
) -> None:
    """When a scheduled PR gets new commits (arm.unseen=True) and
    ci.start.auto_approve approves its held CI, MergePlaybook approves the held
    run without clearing arm.unseen (so pr.fix still requires manual approval)."""
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "merge": {"enabled": True, "update_branch": False},
            "ci": {
                "start": {
                    "auto_approve": {
                        "enabled": True,
                        "by": "maria",
                        "when": ["pr_approved_once"],
                    }
                }
            },
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        pr = make_pr(
            number=42,
            author="ext",
            author_association="FIRST_TIME_CONTRIBUTOR",
            sha="a" * 40,
            labels=["run-ci"],
            files=[PrFile(path="src/a.py")],
            reviews=[Review(id=1, author="bob", state=ReviewEventState.APPROVED)],
            checks=[
                _check(
                    1,
                    "unit",
                    CheckStatus.COMPLETED,
                    CheckConclusion.FAILURE,
                    run_id=100,
                    workflow="CI Test",
                )
            ],
        )
        h.forge.put_pr(pr)
        arm = MergeArm(
            repo=REPO,
            number=42,
            sha="a" * 40,
            armed_by="maria",
            armed_at=T0,
            armer_permission=Permission.ADMIN,
            position=1.0,
        )
        await h.store.save_arm(arm)
        await h.emit(
            Event(
                kind=EventKind.MERGE_ARMED,
                repo=REPO,
                number=42,
                sha="a" * 40,
                payload={"by": "maria", "armed_at": T0.isoformat()},
            )
        )

        # Fix PR merged onto #42 -> new head b*40 with held workflow run 101.
        pr_b = pr.model_copy(
            update={
                "head_sha": "b" * 40,
                "commits": [
                    *pr.commits,
                    Commit(sha="b" * 40, message="Merge fix PR"),
                ],
                "checks": [_held(2, 101, workflow="CI Test")],
            }
        )
        h.forge.put_pr(pr_b)
        await h.emit(
            Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
        )
        assert h.forge.writes_of("approve_workflow_run") == [
            {"repo": REPO, "run_id": 101, "by": "maria"}
        ]
        arm_after = await h.store.get_arm(REPO, 42)
        assert arm_after is not None and arm_after.sha == "b" * 40
        assert arm_after.unseen is True, (
            "rule-based CI auto-approval must not clear arm.unseen for code pushes"
        )
        raw_state = await h.store.get_state(state_key(REPO, 42))
        assert isinstance(raw_state, dict)
        assert not ScheduleState.model_validate(raw_state).approval_needed
    finally:
        await h.close()


async def test_auto_approve_head_approved_by_maintainer_review(tmp_path: Path) -> None:
    """A first-time contributor PR whose current head has a write-access human
    APPROVED review is auto-approved when ``when`` includes ``head_approved``."""
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "ci": {
                "start": {
                    "auto_approve": {
                        "enabled": True,
                        "by": "maria",
                        "when": ["head_approved"],
                    }
                }
            },
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        pr = make_pr(
            number=70,
            author="firsttimer",
            author_association="FIRST_TIME_CONTRIBUTOR",
            sha="a" * 40,
            labels=["run-ci"],
            files=[PrFile(path="src/x.py")],
            checks=[_held(1, 700, workflow="CI Test")],
        )
        h.forge.put_pr(pr)
        await h.poll()
        assert h.forge.writes_of("approve_workflow_run") == []

        # Bob approves the current head -> held run is now auto-approved as maria.
        h.forge.put_pr(
            pr.model_copy(
                update={
                    "reviews": [
                        Review(
                            id=1,
                            author="bob",
                            state=ReviewEventState.APPROVED,
                            commit_sha="a" * 40,
                            submitted_at=T0,
                        )
                    ]
                }
            )
        )
        await h.poll()
        assert h.forge.writes_of("approve_workflow_run") == [
            {"repo": REPO, "run_id": 700, "by": "maria"}
        ]
    finally:
        await h.close()


# -- end-to-end flow tests: failed-CI priority & preemption ----------------------------


@pytest.mark.parametrize("cancel_level", ["shadow", "auto"])
async def test_failed_ci_priority_preempts_other_pr_respecting_policy(
    tmp_path: Path, cancel_level: str
) -> None:
    """When a scheduled PR's previously failed CI enters queued (pending) while
    another PR occupies CI machines, preemption emits ci.cancel governed by
    policy[ci.cancel] (shadow records only; auto cancels on the forge)."""
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "policy": {"ci.cancel": {"level": cancel_level}},
            "ci": {"priority": {"enabled": True, "scope": "scheduled"}},
        },
    )
    try:
        # Round 1: PR #42 is scheduled and CI Test fails on commit a*40.
        pr42_r1 = make_pr(
            number=42,
            sha="a" * 40,
            labels=["run-ci"],
            checks=[
                _check(
                    1,
                    "e2e-gpu",
                    CheckStatus.COMPLETED,
                    CheckConclusion.FAILURE,
                    run_id=420,
                    workflow="CI Test",
                )
            ],
        )
        h.forge.put_pr(pr42_r1)
        await h.store.save_arm(
            MergeArm(
                repo=REPO,
                number=42,
                sha="a" * 40,
                armed_by="maria",
                armed_at=T0,
                armer_permission=Permission.ADMIN,
                position=1.0,
            )
        )
        await h.poll()
        stored_prior = await h.store.get_state(failed_ci_key(REPO, 42))
        assert stored_prior is not None and stored_prior["workflows"] == ["CI Test"]

        # Unscheduled PR #99 is occupying a CI machine (IN_PROGRESS).
        pr99 = make_pr(
            number=99,
            sha="9" * 40,
            labels=["run-ci"],
            checks=[
                _check(
                    9,
                    "e2e-gpu",
                    CheckStatus.IN_PROGRESS,
                    run_id=990,
                    workflow="CI Test",
                )
            ],
        )
        h.forge.put_pr(pr99)

        # Round 2: Fix lands on PR #42 (commit b*40) and CI Test enters QUEUED.
        pr42_r2 = pr42_r1.model_copy(
            update={
                "head_sha": "b" * 40,
                "checks": [
                    _check(
                        2,
                        "e2e-gpu",
                        CheckStatus.QUEUED,
                        run_id=421,
                        workflow="CI Test",
                    )
                ],
            }
        )
        h.forge.put_pr(pr42_r2)
        await h.poll()

        cancels = await h.store.list_actions(
            repo=REPO, number=99, kinds=[ActionKind.CI_CANCEL]
        )
        assert len(cancels) == 1
        assert cancels[0].action.payload["run_ids"] == [990]
        assert "#42" in cancels[0].action.rationale
        if cancel_level == "shadow":
            assert cancels[0].status == ActionStatus.SHADOWED
            assert h.forge.writes_of("cancel_run") == []
        else:
            assert cancels[0].status == ActionStatus.EXECUTED
            assert h.forge.writes_of("cancel_run") == [{"repo": REPO, "run_id": 990}]

        # Once PR #42's CI passes, its prior failure record clears.
        h.forge.put_pr(
            pr42_r2.model_copy(
                update={
                    "checks": [
                        _check(
                            2,
                            "e2e-gpu",
                            CheckStatus.COMPLETED,
                            CheckConclusion.SUCCESS,
                            run_id=421,
                            workflow="CI Test",
                        )
                    ]
                }
            )
        )
        await h.poll()
        assert await h.store.get_state(failed_ci_key(REPO, 42)) is None
    finally:
        await h.close()


async def test_failed_ci_priority_preempts_scheduled_peer_and_records_cancelled(
    tmp_path: Path,
) -> None:
    """When preempt_scheduled is true and a lower-priority scheduled PR is
    cancelled to yield runners, its cancelled run IDs are recorded in
    ScheduleState.cancelled so its own turn reruns them."""
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "policy": {"ci.cancel": {"level": "auto"}},
            "ci": {
                "priority": {
                    "enabled": True,
                    "scope": "scheduled",
                    "preempt_scheduled": True,
                }
            },
        },
    )
    try:
        # PR #42 failed CI Test previously and now reruns (attempt 2 queued).
        pr42 = make_pr(
            number=42,
            sha="a" * 40,
            labels=["run-ci"],
            checks=[
                _check(
                    1,
                    "e2e-gpu",
                    CheckStatus.COMPLETED,
                    CheckConclusion.FAILURE,
                    run_id=420,
                    workflow="CI Test",
                    attempt=1,
                ),
                _check(
                    2,
                    "e2e-gpu",
                    CheckStatus.QUEUED,
                    run_id=420,
                    workflow="CI Test",
                    attempt=2,
                ),
            ],
        )
        pr43 = make_pr(
            number=43,
            sha="c" * 40,
            labels=["run-ci"],
            checks=[
                _check(
                    3,
                    "e2e-gpu",
                    CheckStatus.IN_PROGRESS,
                    run_id=430,
                    workflow="CI Test",
                )
            ],
        )
        h.forge.put_pr(pr42)
        h.forge.put_pr(pr43)
        await h.store.save_arm(
            MergeArm(
                repo=REPO,
                number=42,
                sha="a" * 40,
                armed_by="maria",
                armed_at=T0,
                armer_permission=Permission.ADMIN,
                position=1.0,
            )
        )
        await h.store.save_arm(
            MergeArm(
                repo=REPO,
                number=43,
                sha="c" * 40,
                armed_by="maria",
                armed_at=T1,
                armer_permission=Permission.ADMIN,
                position=2.0,
            )
        )
        await h.poll()
        assert h.forge.writes_of("cancel_run") == [{"repo": REPO, "run_id": 430}]
        raw = await h.store.get_state(state_key(REPO, 43))
        assert isinstance(raw, dict)
        assert ScheduleState.model_validate(raw).cancelled == [430]
    finally:
        await h.close()


# -- web API tests: configuring auto_approve and ci_priority ---------------------------


@contextlib.asynccontextmanager
async def _as(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


async def test_web_ci_start_saves_auto_approve_and_priority_and_exposes_queue_counts(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={"labels": {"roles": {"ci_gate": "run-ci"}}},
    )
    try:
        h.forge.put_pr(
            make_pr(
                number=42,
                labels=["run-ci"],
                checks=[
                    _check(1, "unit", CheckStatus.IN_PROGRESS, run_id=100),
                    _check(2, "e2e", CheckStatus.QUEUED, run_id=100),
                ],
            )
        )
        await h.poll()
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _as(app, "maria") as maria:
            # Enabling auto_approve with empty when is rejected.
            bad = await maria.put(
                f"/api/merge-schedule/{REPO}/ci-start",
                json={
                    "auto_approve": {"enabled": True, "when": []},
                },
            )
            assert bad.status_code == 422

            ok = await maria.put(
                f"/api/merge-schedule/{REPO}/ci-start",
                json={
                    "auto_approve": {
                        "enabled": True,
                        "when": ["known_contributor", "pr_approved_once"],
                        "scheduled_only": False,
                    },
                    "priority": {
                        "enabled": True,
                        "scope": "labeled",
                        "labels": ["run-ci"],
                        "preempt_scheduled": False,
                    },
                },
            )
            assert ok.status_code == 200, ok.text
            assert ok.json()["applied"] is True

            view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
            assert view["ci_start"]["auto_approve"] == {
                "enabled": True,
                "by": "maria",
                "when": ["known_contributor", "pr_approved_once"],
                "scheduled_only": False,
                "allow_workflow_changes": False,
            }
            assert view["ci_priority"] == {
                "enabled": True,
                "scope": "labeled",
                "labels": ["run-ci"],
                "preempt_scheduled": False,
            }
            [row] = view["ci_now"]
            assert row["number"] == 42
            assert row["running_jobs"] == 1 and row["queued_jobs"] == 1
    finally:
        await h.close()
