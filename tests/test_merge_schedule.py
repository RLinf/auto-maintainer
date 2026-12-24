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


"""Merge scheduling: maintainers schedule ready PRs, which take turns when they must
be up to date with the base; the schedule starts CI as the repository starts it,
reruns flakes, sends real failures to the failure lane, and merges what passes."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.actions import ActionKind, ActionStatus
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.merge_gate import MergeArm
from auto_maintainer.domain.merge_schedule import (
    ScheduleState,
    candidate_items,
    only_base_merged,
    state_key,
    turns,
)
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.profile import CiStart
from auto_maintainer.domain.run_ci import (
    ci_view,
    latest_checks,
    plan_run_ci,
    stopped_runs,
)
from auto_maintainer.domain.settings import UserToken
from auto_maintainer.domain.snapshot import (
    CheckConclusion,
    CheckRun,
    CheckStatus,
    Commit,
    PrFile,
    PrState,
    RepoInfo,
    Review,
    ReviewEventState,
)
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

REPO = "acme/widget"
T0 = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
RLINF_START = CiStart(gate_jobs=["check-changes"], summary_jobs=["ci-test-finish"])


def _job(
    id: int,
    name: str,
    conclusion: str | None,
    run_id: int,
    workflow: str = "CI Test",
    attempt: int = 1,
) -> CheckRun:
    return CheckRun(
        id=id,
        name=name,
        workflow=workflow,
        status=CheckStatus.COMPLETED if conclusion else CheckStatus.IN_PROGRESS,
        conclusion=CheckConclusion(conclusion) if conclusion else None,
        run_id=run_id,
        run_attempt=attempt,
    )


# -- reading CI ------------------------------------------------------------------------


def test_only_the_newest_run_of_a_workflow_counts() -> None:
    # A label started a second run; the concurrency group cancelled the first.
    old = _job(1, "check-changes", "failure", 100)
    cancelled = _job(2, "check-changes", "cancelled", 101)
    newest = _job(3, "unit", "success", 102, attempt=2)
    first_try = _job(4, "unit", "failure", 102)
    assert latest_checks([old, cancelled, first_try, newest]) == [newest]
    retried = _job(5, "lint", "success", 103, workflow="Lint", attempt=2)
    failed_before = _job(6, "lint", "failure", 103, workflow="Lint", attempt=1)
    assert latest_checks([failed_before, retried]) == [retried]


def test_gate_and_summary_jobs_are_never_the_failure() -> None:
    # RLinf without run-ci: the gate job fails on purpose, the summary job reports it.
    gated = make_pr(
        labels=[],
        checks=[
            _job(1, "check-changes", "failure", 100),
            _job(2, "unit-tests", "skipped", 100),
            _job(3, "ci-test-finish", "failure", 100),
        ],
    )
    view = ci_view(gated, "run-ci", RLINF_START)
    assert view.state == "gated" and view.failed == []
    # With the label but no run since, CI stopped at its gate: no rerun starts it.
    stopped = gated.model_copy(update={"labels": ["run-ci"]})
    assert ci_view(stopped, "run-ci", RLINF_START).state == "stopped"
    assert plan_run_ci(stopped, "run-ci", RLINF_START).state == "none"
    # A real test failure is the one named, never the summary job.
    real = stopped.model_copy(
        update={
            "checks": [
                _job(4, "check-changes", "success", 101),
                _job(
                    5,
                    "agent-reason-e2e-tests / wideseek-r1-qwen-grpo-test",
                    "failure",
                    101,
                ),
                _job(6, "ci-test-finish", "failure", 101),
            ]
        }
    )
    view = ci_view(real, "run-ci", RLINF_START)
    assert view.state == "failed"
    assert [c.name for c in view.failed] == [
        "agent-reason-e2e-tests / wideseek-r1-qwen-grpo-test"
    ]


def test_a_running_pr_keeps_its_turn_and_waiting_ones_follow_the_order() -> None:
    order = [41, 42, 43]
    states = {
        41: ScheduleState(phase="queued"),
        42: ScheduleState(phase="running"),
        43: ScheduleState(phase="queued"),
    }
    # 41 was moved ahead of 42 while 42 ran: 42 keeps its turn, one at a time.
    assert turns(order, states, True, 3) == [42]
    # Several at once: the running one, then the first waiting ones.
    assert turns(order, states, False, 2) == [42, 41]
    states[42] = ScheduleState(phase="failed")
    assert turns(order, states, True, 3) == [41]


def test_a_pr_is_schedulable_once_it_meets_the_repositorys_target() -> None:
    from auto_maintainer.domain.merge_gate import evaluate_merge_gate
    from auto_maintainer.domain.merge_schedule import left_for_merge, ready_conditions
    from auto_maintainer.domain.profile import RepoProfile

    info = RepoInfo(name=REPO, required_approvals=1, requires_code_owner_reviews=True)

    def gate(pr, profile):  # type: ignore[no-untyped-def]
        return evaluate_merge_gate(
            pr, profile, info, None, {"bob": Permission.WRITE}, set(), {}, False, T0
        )

    # By default, everything the merge rules hold a PR to but CI and being up to
    # date: approved by a writer, but GitHub still waits for a code owner.
    default = RepoProfile(repo=REPO)
    pr = make_pr(
        reviews=[Review(id=1, author="bob", state=ReviewEventState.APPROVED)],
        review_decision="REVIEW_REQUIRED",
        behind_base=True,
    )
    ready = ready_conditions(default)
    back = [i for i in candidate_items(gate(pr, default), ready) if not i.ok]
    assert [i.name for i in back] == ["approvals"] and "a code owner's" in back[
        0
    ].detail
    approved = pr.model_copy(update={"review_decision": "APPROVED"})
    assert not [
        i for i in candidate_items(gate(approved, default), ready) if not i.ok
    ], "behind main is fine: the schedule merges main in before CI"

    # A repository whose reviewers approve after CI schedules before the approvals,
    # and its PRs wait for them after their CI.
    after_ci = RepoProfile.model_validate(
        {
            "repo": REPO,
            "merge": {"schedule": {"ready": ["not_draft", "no_changes_requested"]}},
        }
    )
    ready = ready_conditions(after_ci)
    assert not [i for i in candidate_items(gate(pr, after_ci), ready) if not i.ok]
    assert [i.name for i in left_for_merge(gate(pr, after_ci), ready)] == ["approvals"]


def test_changes_requested_does_not_bypass_missing_code_owner_or_last_push_approvals() -> (
    None
):
    """GitHub's ``reviewDecision`` enum returns ``CHANGES_REQUESTED`` instead of
    ``REVIEW_REQUIRED`` when someone requests changes, masking missing code-owner
    or last-push approvals. A repository that leaves ``no_changes_requested`` out of
    ``merge.schedule.ready`` must still hold the PR on ``approvals`` until required
    code owners (and last push, when configured) approve."""
    from auto_maintainer.domain.codeowners import code_owner_report, parse_codeowners
    from auto_maintainer.domain.merge_gate import evaluate_merge_gate
    from auto_maintainer.domain.merge_schedule import holding_back, ready_conditions
    from auto_maintainer.domain.profile import RepoProfile

    info = RepoInfo(name=REPO, required_approvals=1, requires_code_owner_reviews=True)
    profile = RepoProfile.model_validate(
        {
            "repo": REPO,
            "merge": {
                "schedule": {
                    "ready": [
                        "approvals",
                        "threads_resolved",
                        "not_draft",
                        "no_blocking_labels",
                        "hygiene",
                    ]
                }
            },
        }
    )
    rules = parse_codeowners(
        "/.github @andylin-hao\n"
        "/rlinf/envs @guozhen1997 @andylin-hao\n"
        "/rlinf/models @guozhen1997\n"
    )
    pr = make_pr(
        files=[
            PrFile(path=".github/workflows/ci.yml"),
            PrFile(path="rlinf/envs/bench.py"),
            PrFile(path="rlinf/models/pi0.py"),
        ],
        reviews=[
            Review(id=1, author="qurakchin", state=ReviewEventState.APPROVED),
            Review(id=2, author="anHappyDog", state=ReviewEventState.APPROVED),
            Review(
                id=3, author="guozhen1997", state=ReviewEventState.CHANGES_REQUESTED
            ),
        ],
        review_decision="CHANGES_REQUESTED",
    )
    perms = {
        "qurakchin": Permission.WRITE,
        "anHappyDog": Permission.WRITE,
        "guozhen1997": Permission.ADMIN,
        "andylin-hao": Permission.ADMIN,
    }
    waiting = code_owner_report(rules, pr).waiting
    gate = evaluate_merge_gate(
        pr,
        profile,
        info,
        None,
        perms,
        set(),
        {},
        False,
        T0,
        code_owners_waiting=waiting,
    )
    back = holding_back(gate, ready_conditions(profile))
    assert [i.name for i in back] == ["approvals"]
    assert "andylin-hao, guozhen1997" in back[0].detail
    assert "a code owner's" in back[0].detail

    # Even without CODEOWNERS supplied, CHANGES_REQUESTED + requires_code_owner_reviews
    # conservatively blocks approvals instead of trusting the masked reviewDecision.
    fallback = evaluate_merge_gate(pr, profile, info, None, perms, set(), {}, False, T0)
    assert [i.name for i in holding_back(fallback, ready_conditions(profile))] == [
        "approvals"
    ]

    # Once all code owners approve (even if someone else still requests changes),
    # ``approvals`` passes while ``no_changes_requested`` remains blocked.
    owners_ok_pr = pr.model_copy(
        update={
            "reviews": [
                Review(id=1, author="andylin-hao", state=ReviewEventState.APPROVED),
                Review(id=2, author="guozhen1997", state=ReviewEventState.APPROVED),
                Review(id=3, author="bob", state=ReviewEventState.CHANGES_REQUESTED),
            ],
            "review_decision": "CHANGES_REQUESTED",
        }
    )
    owners_ok_gate = evaluate_merge_gate(
        owners_ok_pr,
        profile,
        info,
        None,
        {**perms, "bob": Permission.WRITE},
        set(),
        {},
        False,
        T0,
        code_owners_waiting=code_owner_report(rules, owners_ok_pr).waiting,
    )
    assert holding_back(owners_ok_gate, ready_conditions(profile)) == []
    assert any(
        i.name == "no_changes_requested" and not i.ok for i in owners_ok_gate.items
    )

    # GitHub's APPROVED decision is authoritative (e.g. team-owned CODEOWNERS).
    team_approved = evaluate_merge_gate(
        pr.model_copy(update={"review_decision": "APPROVED"}),
        profile,
        info,
        None,
        perms,
        set(),
        {},
        False,
        T0,
        code_owners_waiting=[["RLinf/core-team"]],
    )
    assert holding_back(team_approved, ready_conditions(profile)) == []

    # Last-push approval is also enforced when CHANGES_REQUESTED masks REVIEW_REQUIRED.
    last_push_info = RepoInfo(
        name=REPO, required_approvals=1, requires_last_push_approval=True
    )
    stale_pr = make_pr(
        sha="b" * 40,
        reviews=[
            Review(
                id=1,
                author="qurakchin",
                state=ReviewEventState.APPROVED,
                commit_sha="a" * 40,
            ),
            Review(
                id=2,
                author="guozhen1997",
                state=ReviewEventState.CHANGES_REQUESTED,
                commit_sha="b" * 40,
            ),
        ],
        review_decision="CHANGES_REQUESTED",
    )
    stale_gate = evaluate_merge_gate(
        stale_pr, profile, last_push_info, None, perms, set(), {}, False, T0
    )
    stale_back = holding_back(stale_gate, ready_conditions(profile))
    assert [i.name for i in stale_back] == ["approvals"]
    assert "latest commit" in stale_back[0].detail

    fresh_pr = stale_pr.model_copy(
        update={
            "reviews": [
                Review(
                    id=1,
                    author="qurakchin",
                    state=ReviewEventState.APPROVED,
                    commit_sha="b" * 40,
                ),
                Review(
                    id=2,
                    author="guozhen1997",
                    state=ReviewEventState.CHANGES_REQUESTED,
                    commit_sha="b" * 40,
                ),
            ]
        }
    )
    fresh_gate = evaluate_merge_gate(
        fresh_pr, profile, last_push_info, None, perms, set(), {}, False, T0
    )
    assert holding_back(fresh_gate, ready_conditions(profile)) == []


def test_a_check_that_only_warns_may_stay_unpassed() -> None:
    from auto_maintainer.domain.merge_gate import evaluate_merge_gate
    from auto_maintainer.domain.profile import RepoProfile

    # GitHub's DCO app asks for action when a commit is not signed off: that is a
    # check that did not pass, not a workflow waiting for a maintainer's approval.
    dco = CheckRun(
        id=9,
        name="DCO",
        status=CheckStatus.COMPLETED,
        conclusion=CheckConclusion.ACTION_REQUIRED,
    )
    assert not dco.awaiting_approval
    held = _job(10, "unit", None, 77, workflow="CI").model_copy(
        update={
            "status": CheckStatus.QUEUED,
            "conclusion": CheckConclusion.ACTION_REQUIRED,
        }
    )
    assert held.awaiting_approval
    pr = make_pr(
        reviews=[Review(id=1, author="bob", state=ReviewEventState.APPROVED)],
        checks=[dco, _job(11, "lint", "success", 78, workflow="Lint")],
    )
    info = RepoInfo(name=REPO, required_checks=["DCO", "lint"], required_approvals=1)

    def outcome(profile):  # type: ignore[no-untyped-def]
        return evaluate_merge_gate(
            pr, profile, info, None, {"bob": Permission.WRITE}, set(), {}, False, T0
        )

    strict = RepoProfile(repo=REPO)
    assert any(i.name == "check:DCO" and not i.ok for i in outcome(strict).items)
    lenient = RepoProfile.model_validate(
        {"repo": REPO, "ci": {"start": {"optional_checks": ["DCO"]}}}
    )
    unpassed = [
        i for i in outcome(lenient).items if i.name.startswith("check:") and not i.ok
    ]
    assert unpassed == []
    assert ci_view(pr, None, lenient.ci.start).state == "passed"


def test_only_a_base_merge_by_the_scheduler_keeps_the_schedule() -> None:
    armed = Commit(sha="a" * 40, message="fix: x", author_login="alice")
    merge = Commit(
        sha="b" * 40,
        message="Merge branch 'main' into fix-x",
        author_login="maria",
    )
    pr = make_pr(sha="b" * 40, commits=[armed, merge])
    assert only_base_merged(pr, "a" * 40, {"maria", "am-bot"})
    assert not only_base_merged(pr, "a" * 40, {"am-bot"}), "someone else merged it"
    pushed = Commit(sha="c" * 40, message="more", author_login="alice")
    assert not only_base_merged(
        pr.model_copy(update={"commits": [armed, merge, pushed], "head_sha": "c" * 40}),
        "a" * 40,
        {"maria"},
    )


# -- the flow --------------------------------------------------------------------------


@pytest.fixture
async def harness(tmp_path: Path) -> AsyncIterator[Harness]:
    # Every action stays at its default level, shadow: what the schedule does, it
    # does because a maintainer scheduled the PR.
    h = await Harness.create(
        tmp_path,
        layer={
            "extends": ["github-actions"],
            "merge": {"enabled": True},
            "ci": {
                "required_workflows": ["CI"],
                "start": {"gate_jobs": ["check-changes"], "start_minutes": 20},
            },
            "labels": {"roles": {"ci_gate": "run-ci"}},
        },
    )
    h.forge.set_permission(REPO, "bob", Permission.WRITE)
    await h.service.a.user_tokens.set("maria", UserToken(token="m"))
    yield h
    await h.close()


def _ready(number: int, sha: str, checks: list[CheckRun], **kw: Any):
    from auto_maintainer.domain.snapshot import Mergeable

    # GitHub has worked out whether it merges cleanly, as it has for most PRs.
    kw.setdefault("mergeable", Mergeable.MERGEABLE)
    return make_pr(
        number=number,
        sha=sha,
        title=f"change {number}",
        labels=kw.pop("labels", ["run-ci"]),
        files=[PrFile(path=f"src/m{number}.py", additions=5)],
        commits=[Commit(sha=sha, message=f"change {number}", author_login="alice")],
        reviews=[
            Review(
                id=number,
                author="bob",
                state=ReviewEventState.APPROVED,
                commit_sha=sha,
            )
        ],
        checks=checks,
        **kw,
    )


def _ci(number: int, conclusion: str | None, run: int | None = None) -> list[CheckRun]:
    return [_job(number * 10, "unit", conclusion, run or number * 100, workflow="CI")]


async def _schedule(h: Harness, number: int, by: str = "maria", **kw: Any) -> None:
    pr = await h.forge.get_pr(REPO, number)
    assert pr is not None
    at = h.clock.now()
    await h.store.save_arm(
        MergeArm(
            repo=REPO,
            number=number,
            sha=pr.head_sha,
            armed_by=by,
            armed_at=at,
            armer_permission=Permission.ADMIN,
            position=float(number),
            **kw,
        )
    )
    await h.service.bus.publish(
        Event(
            kind=EventKind.MERGE_ARMED,
            repo=REPO,
            number=number,
            payload={"by": by, "armed_at": at.isoformat()},
        )
    )


async def _phase(h: Harness, number: int) -> ScheduleState:
    return ScheduleState.model_validate(
        await h.store.get_state(state_key(REPO, number)) or {}
    )


async def test_scheduled_prs_merge_one_at_a_time_in_the_maintainers_order(
    harness: Harness,
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success")))
    h.forge.put_pr(_ready(43, "c" * 40, _ci(43, "success")))
    merge = h.forge.merge

    async def merge_and_move_main(repo, number, *args, **kwargs):  # type: ignore[no-untyped-def]
        out = await merge(repo, number, *args, **kwargs)
        for (r, n), pr in list(h.forge.prs.items()):
            if r == repo and n != number and pr.state == PrState.OPEN:
                h.forge.put_pr(pr.model_copy(update={"behind_base": True}))
        return out

    h.forge.merge = merge_and_move_main  # type: ignore[method-assign]
    await _schedule(h, 42)
    await _schedule(h, 43)
    await h.settle()
    # 42 merges first; merging puts 43 behind main, which it must be up to date with.
    assert [w["number"] for w in h.forge.writes_of("merge")] == [42]
    [update] = h.forge.writes_of("update_branch")
    assert update["number"] == 43
    assert update["author"] == "maria", (
        "a base merge is a commit, made as the scheduler"
    )
    assert (await _phase(h, 43)).phase == "updating"

    # The base merge lands; 43's CI runs again at the new head and passes.
    pr = await h.forge.get_pr(REPO, 43)
    merged_in = Commit(
        sha="e" * 40, message="Merge branch 'main' into x", author_login="maria"
    )
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": "e" * 40,
                "behind_base": False,
                "commits": [*pr.commits, merged_in],
                "checks": _ci(43, "success", run=4301),
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=43, sha="e" * 40)
    )
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("merge")] == [42, 43]
    merged = await h.store.get_state(f"merge-schedule-merged:{REPO}")
    assert [m["number"] for m in merged] == [43, 42]


async def test_scheduling_starts_ci_with_the_gate_label_and_reruns_a_flake(
    harness: Harness,
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, [], labels=[]))
    await _schedule(h, 42)
    await h.settle()
    [label] = [w for w in h.forge.writes_of("add_labels") if w["number"] == 42]
    assert label["labels"] == ["run-ci"]
    assert (await _phase(h, 42)).phase == "starting"

    # CI runs and a job flakes on the network: the schedule reruns it.
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.job_logs[420] = "npm ERR! network ECONNRESET while fetching\n"
    h.forge.put_pr(
        pr.model_copy(update={"labels": ["run-ci"], "checks": _ci(42, "failure")})
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 4200}]
    assert (await _phase(h, 42)).phase == "rerunning"
    [rerun] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.CI_RERUN_FAILED])
    assert rerun.status == ActionStatus.EXECUTED and rerun.approver == "maria"


async def test_a_real_failure_goes_to_the_failure_lane_and_the_next_pr_goes(
    harness: Harness,
) -> None:
    h = harness
    h.runner.on(
        "ci_diagnose",
        lambda t: {
            "category": "pr_caused",
            "confidence": 0.8,
            "explanation": "it breaks",
        },
    )
    h.runner.on(
        "ci_root_cause",
        lambda t: {
            "causes": [
                {
                    "jobs": ["unit"],
                    "failing": "tests/test_m.py::test_x",
                    "origin": "change",
                    "cause": "The new branch returns None.",
                    "confidence": 0.8,
                }
            ]
        },
    )
    h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "failure")))
    h.forge.put_pr(_ready(43, "c" * 40, _ci(43, "success")))
    await _schedule(h, 42)
    await _schedule(h, 43)
    await h.settle()
    failed = await _phase(h, 42)
    assert failed.phase == "failed" and failed.failed_jobs == ["unit"]
    assert any("The new branch returns None." in c for c in failed.causes)
    assert [w["number"] for w in h.forge.writes_of("merge")] == [43]


async def test_a_pr_waits_for_approvals_after_its_ci_without_holding_the_turn(
    tmp_path: Path,
) -> None:
    # A repository whose reviewers approve once CI passed schedules before them.
    h = await Harness.create(
        tmp_path,
        layer={
            "extends": ["github-actions"],
            "merge": {
                "enabled": True,
                "schedule": {"ready": ["not_draft", "no_changes_requested"]},
            },
            "ci": {"required_workflows": ["CI"]},
            "labels": {"roles": {"ci_gate": "run-ci"}},
        },
    )
    h.forge.set_permission(REPO, "bob", Permission.WRITE)
    await h.service.a.user_tokens.set("maria", UserToken(token="m"))
    unapproved = _ready(42, "a" * 40, _ci(42, "success")).model_copy(
        update={"reviews": []}
    )
    h.forge.put_pr(unapproved)
    h.forge.put_pr(_ready(43, "c" * 40, _ci(43, "success")))
    merge = h.forge.merge

    async def merge_and_move_main(repo, number, *args, **kwargs):  # type: ignore[no-untyped-def]
        out = await merge(repo, number, *args, **kwargs)
        for (r, n), pr in list(h.forge.prs.items()):
            if r == repo and n != number and pr.state == PrState.OPEN:
                h.forge.put_pr(pr.model_copy(update={"behind_base": True}))
        return out

    h.forge.merge = merge_and_move_main  # type: ignore[method-assign]
    await _schedule(h, 42)
    await _schedule(h, 43)
    await h.settle()
    # 42's CI passed but nobody approved it: 43 takes the turn and merges.
    waiting = await _phase(h, 42)
    assert waiting.phase == "approval" and "approvals" in waiting.detail
    assert [w["number"] for w in h.forge.writes_of("merge")] == [43]
    assert not h.forge.writes_of("update_branch"), "it does not chase main meanwhile"

    # Approved now: it takes a turn, merges main in, its CI passes again, it merges.
    pr = await h.forge.get_pr(REPO, 42)
    approved = Review(
        id=8, author="bob", state=ReviewEventState.APPROVED, commit_sha="a" * 40
    )
    h.forge.put_pr(pr.model_copy(update={"reviews": [approved]}))
    await h.emit(Event(kind=EventKind.PR_REVIEW_SUBMITTED, repo=REPO, number=42))
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("update_branch")] == [42]
    pr = await h.forge.get_pr(REPO, 42)
    merged_in = Commit(
        sha="e" * 40, message="Merge branch 'main' into x", author_login="maria"
    )
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": "e" * 40,
                "behind_base": False,
                "commits": [*pr.commits, merged_in],
                "checks": _ci(42, "success", run=4201),
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="e" * 40)
    )
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("merge")] == [43, 42]
    await h.close()


async def test_the_repositorys_target_can_be_set_on_the_page(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    unapproved = _ready(42, "a" * 40, []).model_copy(update={"reviews": []})
    h.forge.put_pr(unapproved)
    h.forge.put_pr(_ready(43, "c" * 40, [], behind_base=True))
    await h.poll()
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert [c["number"] for c in view["candidates"]] == [43], "behind main is fine"
        assert view["rules"]["ready_set"] is False
        out = (
            await maria.put(
                f"/api/merge-schedule/{REPO}/ready",
                json={"ready": ["not_draft", "no_conflict"]},
            )
        ).json()
        assert out["applied"], out
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert [c["number"] for c in view["candidates"]] == [42, 43]
        assert view["rules"]["ready"] == ["not_draft", "no_conflict"]
        bad = await maria.put(
            f"/api/merge-schedule/{REPO}/ready", json={"ready": ["passes_ci"]}
        )
        assert bad.status_code == 422


async def test_the_page_reads_reviewers_permissions_at_once(
    harness: Harness, tmp_path: Path
) -> None:
    """Reviewers' permissions are kept ten minutes for the views; once they run out,
    the page reads them all in parallel, not one PR's reviewer after another's."""
    h = harness
    reviewers = [f"r{i}" for i in range(6)]
    for i, login in enumerate(reviewers):
        h.forge.set_permission(REPO, login, Permission.WRITE)
        pr = _ready(50 + i, f"{i:x}" * 40, [])
        h.forge.put_pr(
            pr.model_copy(
                update={
                    "reviews": [
                        r.model_copy(update={"author": login}) for r in pr.reviews
                    ]
                }
            )
        )
    await h.poll()
    read = h.forge.get_permission
    running = most = 0
    all_entered = asyncio.Event()

    async def slow(repo: str, login: str) -> Permission:
        nonlocal running, most
        if login in reviewers:
            running += 1
            most = max(most, running)
            if running == len(reviewers):
                all_entered.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(all_entered.wait(), timeout=2.0)
            running -= 1
        return await read(repo, login)

    h.forge.get_permission = slow  # type: ignore[method-assign]
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
    assert {c["number"] for c in view["candidates"]} == {50 + i for i in range(6)}
    assert most == len(reviewers)


async def test_ci_that_does_not_start_is_looked_into_once(harness: Harness) -> None:
    h = harness
    looks: list[str] = []

    def stalled(task):  # type: ignore[no-untyped-def]
        looks.append(task.prompt)
        return {
            "cause": "A required status from the docs service never reported.",
            "step": "maintainer",
            "for_maintainer": "Check the docs build.",
        }

    h.runner.on("ci_diagnose", stalled)
    h.forge.put_pr(_ready(42, "a" * 40, []))
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "starting" and not looks
    h.clock.advance(minutes=25)
    await h.service.engine.tick()
    await h.settle()
    assert len(looks) == 1 and "has not started" in looks[0]
    state = await _phase(h, 42)
    assert "never reported" in state.finding
    h.clock.advance(minutes=25)
    await h.service.engine.tick()
    await h.settle()
    assert len(looks) == 1, "once per head"


async def test_a_pr_held_back_waits_without_its_turn(harness: Harness) -> None:
    h = harness
    pr = _ready(42, "a" * 40, _ci(42, "success"))
    h.forge.put_pr(
        pr.model_copy(
            update={
                "reviews": [
                    *pr.reviews,
                    Review(
                        id=9, author="carol", state=ReviewEventState.CHANGES_REQUESTED
                    ),
                ]
            }
        )
    )
    h.forge.put_pr(_ready(43, "c" * 40, _ci(43, "success")))
    await _schedule(h, 42)
    await _schedule(h, 43)
    await h.settle()
    held = await _phase(h, 42)
    assert held.phase == "held" and "carol" in held.detail
    assert [w["number"] for w in h.forge.writes_of("merge")] == [43]


async def test_scheduling_a_pr_again_leaves_one_job_driving_it(
    harness: Harness,
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, None)))
    await _schedule(h, 42)
    await h.settle()
    # Unscheduled and scheduled again before the first job wakes to its unscheduling.
    await h.store.delete_arm(REPO, 42)
    await h.service.bus.publish(
        Event(kind=EventKind.MERGE_DISARMED, repo=REPO, number=42)
    )
    h.clock.advance(minutes=1)
    await _schedule(h, 42)
    await h.settle()
    jobs = [j for j in await h.store.list_jobs() if j.playbook == "merge"]
    first = min(jobs, key=lambda j: j.created_at)
    assert first.result == {"done": "scheduled again since"}, first.result
    assert (await _phase(h, 42)).phase == "running", "the new schedule's state stays"
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(pr.model_copy(update={"checks": _ci(42, "success")}))
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    merges = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_MERGE])
    assert len(merges) == 1, "one job drives the PR"


async def test_the_schedule_approves_only_its_schedulers_steps_at_the_armed_head(
    harness: Harness,
) -> None:
    from auto_maintainer.domain.actions import RerunPayload, make_action

    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "failure")))
    await h.store.save_arm(
        MergeArm(repo=REPO, number=42, sha="a" * 40, armed_by="maria", armed_at=T0)
    )

    def rerun(by: str, sha: str):  # type: ignore[no-untyped-def]
        action = make_action(
            ActionKind.CI_RERUN_FAILED,
            REPO,
            RerunPayload(run_id=4200),
            number=42,
            head_sha=sha,
            discriminator=f"t:{by}:{sha[:3]}",
            draft_for=by,
        )
        action.provenance.scheduled_by = by
        return action

    walt = await h.service.pipeline.submit(rerun("walt", "a" * 40))
    stale = await h.service.pipeline.submit(rerun("maria", "f" * 40))
    assert walt.status == stale.status == ActionStatus.PROPOSED
    ok = await h.service.pipeline.submit(rerun("maria", "a" * 40))
    assert ok.status in (
        ActionStatus.QUEUED,
        ActionStatus.INTENT,
        ActionStatus.EXECUTED,
    )


async def test_automatic_scheduling_arms_ready_prs_as_the_maintainer_who_chose_it(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "merge": {
                "enabled": True,
                "schedule": {"auto": True, "auto_by": "maria"},
            },
            "ci": {"required_workflows": ["CI"]},
        },
    )
    try:
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        held = [
            _job(1, "unit", None, 7, workflow="CI").model_copy(
                update={
                    "status": CheckStatus.QUEUED,
                    "conclusion": CheckConclusion.ACTION_REQUIRED,
                }
            )
        ]
        h.forge.put_pr(_ready(42, "a" * 40, held, labels=[]))
        h.forge.put_pr(_ready(44, "b" * 40, [], labels=[], is_draft=True))
        await h.emit(Event(kind=EventKind.PR_RECONCILED, repo=REPO, number=42))
        await h.emit(Event(kind=EventKind.PR_RECONCILED, repo=REPO, number=44))
        await h.settle()
        arm = await h.store.get_arm(REPO, 42)
        assert arm is not None and arm.armed_by == "maria" and arm.auto
        assert await h.store.get_arm(REPO, 44) is None, "a draft is not ready"
        # The fork's workflows wait for a person: automatic scheduling never saw it,
        # so approving them is proposed to maria rather than done.
        assert not h.forge.writes_of("approve_workflow_run")
        state = await _phase(h, 42)
        assert state.approval_needed and "until maria approves" in state.detail
        [card] = await h.store.list_actions(
            repo=REPO, kinds=[ActionKind.CI_APPROVE_RUN]
        )
        assert card.status == ActionStatus.PROPOSED
        assert card.action.draft_for == "maria" and card.action.payload["run_ids"] == [
            7
        ]
        proposal = await h.store.proposal_for_action(card.action.id)
        assert proposal is not None
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        await h.service.pipeline.approve(proposal.id, "maria", post_as="maria")
        await h.settle()
        assert h.forge.writes_of("approve_workflow_run") == [
            {"repo": REPO, "run_id": 7, "by": "maria"}
        ]
    finally:
        await h.close()


@pytest.mark.parametrize(
    ("auto", "pushed_as", "seen"),
    [(False, "maria", True), (False, "walt", False), (True, "maria", False)],
)
async def test_new_commits_keep_a_schedule_and_only_the_schedulers_own_keep_it_seen(
    harness: Harness, auto: bool, pushed_as: str, seen: bool
) -> None:
    """A push after scheduling keeps the PR in the order, as GitHub's own rules let
    its approvals stand. Code its scheduler did not see (someone else's push, or an
    arm automatic scheduling made) gets no approval of a fork's held workflows as
    them: that waits for them."""
    from auto_maintainer.domain.actions import FixPrPayload, make_action
    from auto_maintainer.domain.records import ActionRecord

    h = harness
    pr = _ready(42, "a" * 40, _ci(42, None))
    h.forge.put_pr(pr)
    await _schedule(h, 42, auto=auto)
    await h.settle()
    # An agent's fix, approved and pushed onto the PR's branch through the service.
    fix = make_action(
        ActionKind.PR_FIX,
        REPO,
        FixPrPayload(
            title="fix", body="", patch="", base_sha="a" * 40, target="branch"
        ),
        number=42,
        head_sha="a" * 40,
        discriminator="fix",
    )
    await h.store.add_action(
        ActionRecord(
            action=fix,
            status=ActionStatus.EXECUTED,
            post_as=pushed_as,
            external_ref={"sha": "c" * 40},
        )
    )
    held = _job(420, "unit", None, 4300, workflow="CI").model_copy(
        update={
            "status": CheckStatus.QUEUED,
            "conclusion": CheckConclusion.ACTION_REQUIRED,
        }
    )
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": "c" * 40,
                "commits": [
                    *pr.commits,
                    Commit(sha="c" * 40, message="fix", author_login=pushed_as),
                ],
                "checks": [held],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "c" * 40, "it stays scheduled"
    assert arm.unseen == (not seen)
    approved = h.forge.writes_of("approve_workflow_run")
    assert approved == ([{"repo": REPO, "run_id": 4300, "by": "maria"}] if seen else [])
    if not seen:
        state = await _phase(h, 42)
        assert state.approval_needed and "until maria approves" in state.detail


async def test_manual_ci_approval_by_scheduler_clears_unseen_and_resumes_auto_approval(
    harness: Harness,
) -> None:
    """Once the maintainer who scheduled a PR by hand manually approves held CI at
    its unseen head, ``MergeArm.unseen`` clears so later steps from that head (such
    as a base merge that triggers held fork workflows again) auto-approve as them;
    another author push marks it unseen again."""
    h = harness
    pr = _ready(42, "a" * 40, _ci(42, None))
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()

    def _held(run_id: int, check_id: int) -> CheckRun:
        return _job(check_id, "unit", None, run_id, workflow="CI").model_copy(
            update={
                "status": CheckStatus.QUEUED,
                "conclusion": CheckConclusion.ACTION_REQUIRED,
            }
        )

    # Author pushes new commits: arm becomes unseen and held CI waits for maria.
    pr_b = pr.model_copy(
        update={
            "head_sha": "b" * 40,
            "commits": [*pr.commits, Commit(sha="b" * 40, message="author fix")],
            "checks": [_held(4300, 420)],
        }
    )
    h.forge.put_pr(pr_b)
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40 and arm.unseen
    assert not h.forge.writes_of("approve_workflow_run")
    assert (await _phase(h, 42)).approval_needed

    # Maria approves the held workflow run as herself: arm.unseen clears.
    [card] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.CI_APPROVE_RUN])
    proposal = await h.store.proposal_for_action(card.action.id)
    assert proposal is not None
    await h.service.pipeline.approve(proposal.id, "maria", post_as="maria")
    await h.settle()
    assert h.forge.writes_of("approve_workflow_run") == [
        {"repo": REPO, "run_id": 4300, "by": "maria"}
    ]
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40 and not arm.unseen
    assert not (await _phase(h, 42)).approval_needed

    # Base moves: the schedule merges base in and GitHub holds CI again on the merge
    # commit; because arm.unseen is clear, the schedule auto-approves as maria.
    h.forge.put_pr(
        pr_b.model_copy(update={"behind_base": True, "checks": _ci(42, None)})
    )
    await h.emit(Event(kind=EventKind.MERGE_QUEUE, repo=REPO, number=42))
    await h.settle()
    assert h.forge.writes_of("update_branch")
    pr_c = pr_b.model_copy(
        update={
            "head_sha": "c" * 40,
            "behind_base": False,
            "commits": [
                *pr_b.commits,
                Commit(
                    sha="c" * 40,
                    message="Merge branch 'main' into change-42",
                    author_login="maria",
                ),
            ],
            "checks": [_held(4301, 421)],
        }
    )
    h.forge.put_pr(pr_c)
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "c" * 40 and not arm.unseen
    assert h.forge.writes_of("approve_workflow_run") == [
        {"repo": REPO, "run_id": 4300, "by": "maria"},
        {"repo": REPO, "run_id": 4301, "by": "maria"},
    ]
    assert not (await _phase(h, 42)).approval_needed

    # Another author push marks the arm unseen again.
    pr_d = pr_c.model_copy(
        update={
            "head_sha": "d" * 40,
            "commits": [
                *pr_c.commits,
                Commit(sha="d" * 40, message="more from author"),
            ],
            "checks": [_held(4302, 422)],
        }
    )
    h.forge.put_pr(pr_d)
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="d" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "d" * 40 and arm.unseen
    assert len(h.forge.writes_of("approve_workflow_run")) == 2
    assert (await _phase(h, 42)).approval_needed


@pytest.mark.parametrize("before_sync", [False, True])
async def test_run_ci_button_by_scheduler_clears_unseen(
    harness: Harness, tmp_path: Path, before_sync: bool
) -> None:
    """Approving held CI from the PR page (``POST /api/prs/.../ci``) as the
    scheduler clears ``MergeArm.unseen`` whether it happens after or before the
    schedule processes the new head."""
    h = harness
    pr = _ready(42, "a" * 40, _ci(42, None))
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()

    held = _job(420, "unit", None, 4300, workflow="CI").model_copy(
        update={
            "status": CheckStatus.QUEUED,
            "conclusion": CheckConclusion.ACTION_REQUIRED,
        }
    )
    pr_b = pr.model_copy(
        update={
            "head_sha": "b" * 40,
            "commits": [*pr.commits, Commit(sha="b" * 40, message="author fix")],
            "checks": [held],
        }
    )
    h.forge.put_pr(pr_b)
    if not before_sync:
        await h.emit(
            Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
        )
        await h.settle()
        arm = await h.store.get_arm(REPO, 42)
        assert arm is not None and arm.sha == "b" * 40 and arm.unseen

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        res = await maria.post(f"/api/prs/{REPO}/42/ci")
        assert res.status_code == 200
        assert res.json()["actions"][0]["kind"] == "ci.approve_run"
    await h.settle()
    if before_sync:
        await h.emit(
            Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
        )
        await h.settle()

    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40 and not arm.unseen
    assert h.forge.writes_of("approve_workflow_run") == [
        {"repo": REPO, "run_id": 4300, "by": "maria"}
    ]


async def test_schedulers_pr_fix_clears_unseen_after_author_commits(
    harness: Harness,
) -> None:
    """When ``arm.unseen`` became True after author commits, the scheduler pushing
    a ``pr.fix`` onto the PR's branch as themselves clears ``arm.unseen`` so held
    CI resumes auto-approving."""
    from auto_maintainer.domain.actions import FixPrPayload, make_action
    from auto_maintainer.domain.records import ActionRecord

    h = harness
    pr = _ready(42, "a" * 40, _ci(42, None))
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()

    # Author pushes b*40: arm becomes unseen.
    pr_b = pr.model_copy(
        update={
            "head_sha": "b" * 40,
            "commits": [*pr.commits, Commit(sha="b" * 40, message="author commit")],
        }
    )
    h.forge.put_pr(pr_b)
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40 and arm.unseen

    # Maria pushes a pr.fix onto the PR's branch at b*40 -> c*40.
    fix = make_action(
        ActionKind.PR_FIX,
        REPO,
        FixPrPayload(
            title="fix", body="", patch="", base_sha="b" * 40, target="branch"
        ),
        number=42,
        head_sha="b" * 40,
        discriminator="fix-after-unseen",
    )
    await h.store.add_action(
        ActionRecord(
            action=fix,
            status=ActionStatus.EXECUTED,
            post_as="maria",
            external_ref={"sha": "c" * 40},
        )
    )
    held = _job(421, "unit", None, 4301, workflow="CI").model_copy(
        update={
            "status": CheckStatus.QUEUED,
            "conclusion": CheckConclusion.ACTION_REQUIRED,
        }
    )
    h.forge.put_pr(
        pr_b.model_copy(
            update={
                "head_sha": "c" * 40,
                "commits": [
                    *pr_b.commits,
                    Commit(sha="c" * 40, message="fix", author_login="maria"),
                ],
                "checks": [held],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "c" * 40 and not arm.unseen
    assert h.forge.writes_of("approve_workflow_run") == [
        {"repo": REPO, "run_id": 4301, "by": "maria"}
    ]
    assert not (await _phase(h, 42)).approval_needed


async def test_schedulers_merge_base_pr_fix_clears_unseen_and_resumes_auto_approval(
    harness: Harness,
) -> None:
    """When ``arm.unseen`` became True after author commits and the schedule's
    ``merge_base`` resolution produces a ``pr.fix`` (``Merge main into #42``)
    that the scheduler manually approves and pushes as themselves, the
    ``only_base_merged`` branch in ``_new_head`` clears ``arm.unseen`` so held
    CI at the resolved head auto-approves as the scheduler."""
    from auto_maintainer.domain.ports import ConflictSides
    from auto_maintainer.domain.snapshot import Mergeable

    h = harness
    pr = _ready(42, "a" * 40, _ci(42, None))
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()

    # Author pushes b*40, which conflicts with main: arm becomes unseen, the
    # schedule sets updated_from=b*40, runs merge_base, and proposes pr.fix.
    h.service.a.workspace.merge_conflicts = {"README.md": CONFLICTED}  # type: ignore[attr-defined]
    h.service.a.workspace.merge_sides = {  # type: ignore[attr-defined]
        "README.md": ConflictSides(
            base="intro\n", ours="intro\nours line\n", theirs="intro\ntheirs line\n"
        )
    }
    h.runner.on("fix", _resolving("intro\nours line\ntheirs line\n"))
    pr_b = pr.model_copy(
        update={
            "head_sha": "b" * 40,
            "mergeable": Mergeable.CONFLICTING,
            "commits": [*pr.commits, Commit(sha="b" * 40, message="author commit")],
        }
    )
    h.forge.put_pr(pr_b)
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40 and arm.unseen
    state = await _phase(h, 42)
    assert state.updated_from == "b" * 40 and state.phase == "resolving"
    [fix] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    assert fix.status == ActionStatus.PROPOSED
    assert fix.action.payload["title"] == "Merge main into #42"
    assert fix.action.payload["target"] == "branch"

    # Maria manually approves and pushes the conflict-resolution pr.fix as herself.
    proposal = await h.store.proposal_for_action(fix.action.id)
    assert proposal is not None
    await h.service.pipeline.approve(proposal.id, "maria", post_as="maria")
    await h.settle()
    [fix_after] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    assert fix_after.status == ActionStatus.EXECUTED
    assert fix_after.external_ref["sha"] == "c" * 40
    publisher = await h.service.a.publisher_for_user("maria", None)  # type: ignore[misc]
    [pushed] = publisher.published
    assert pushed["message"].startswith("Merge main into #42")

    # The resolved head lands with held CI: only_base_merged matches, _scheduler_pushed
    # clears arm.unseen, and held CI auto-approves as maria.
    held = _job(421, "unit", None, 4301, workflow="CI").model_copy(
        update={
            "status": CheckStatus.QUEUED,
            "conclusion": CheckConclusion.ACTION_REQUIRED,
        }
    )
    h.forge.put_pr(
        pr_b.model_copy(
            update={
                "head_sha": "c" * 40,
                "mergeable": Mergeable.MERGEABLE,
                "commits": [
                    *pr_b.commits,
                    Commit(
                        sha="c" * 40,
                        message=pushed["message"],
                        author_login="maria",
                    ),
                ],
                "checks": [held],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "c" * 40 and not arm.unseen
    assert h.forge.writes_of("approve_workflow_run") == [
        {"repo": REPO, "run_id": 4301, "by": "maria"}
    ]
    assert not (await _phase(h, 42)).approval_needed


async def test_only_base_merged_waits_for_pushing_pr_fix_before_clearing_unseen(
    harness: Harness,
) -> None:
    """If ``PR_SYNCHRONIZED`` arrives for a ``merge_base`` ``pr.fix`` while the
    action is still ``INTENT``, the ``only_base_merged`` branch waits for the push
    to be recorded so ``arm.unseen`` clears once ``ACTION_EXECUTED`` arrives."""
    from auto_maintainer.domain.actions import FixPrPayload, make_action
    from auto_maintainer.domain.merge_schedule import state_key
    from auto_maintainer.domain.records import ActionRecord

    h = harness
    pr = _ready(42, "a" * 40, _ci(42, None))
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()

    # Author pushes b*40: arm becomes unseen.
    pr_b = pr.model_copy(
        update={
            "head_sha": "b" * 40,
            "commits": [*pr.commits, Commit(sha="b" * 40, message="author commit")],
        }
    )
    h.forge.put_pr(pr_b)
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40 and arm.unseen

    # Simulate updated_from=b*40 and an in-flight (INTENT) merge_base pr.fix by maria.
    state = await _phase(h, 42)
    state.updated_from = "b" * 40
    await h.store.set_state(state_key(REPO, 42), state.model_dump(mode="json"))
    fix = make_action(
        ActionKind.PR_FIX,
        REPO,
        FixPrPayload(
            title="Merge main into #42",
            body="",
            patch="",
            base_sha="b" * 40,
            target="branch",
            merge_ref="main",
        ),
        number=42,
        head_sha="b" * 40,
        discriminator="resolve-in-flight",
    )
    await h.store.add_action(
        ActionRecord(
            action=fix,
            status=ActionStatus.INTENT,
            post_as="maria",
        )
    )
    held = _job(421, "unit", None, 4301, workflow="CI").model_copy(
        update={
            "status": CheckStatus.QUEUED,
            "conclusion": CheckConclusion.ACTION_REQUIRED,
        }
    )
    h.forge.put_pr(
        pr_b.model_copy(
            update={
                "head_sha": "c" * 40,
                "commits": [
                    *pr_b.commits,
                    Commit(
                        sha="c" * 40,
                        message="Merge main into #42",
                        author_login="maria",
                    ),
                ],
                "checks": [held],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40 and arm.unseen
    assert not h.forge.writes_of("approve_workflow_run")

    # Executor finishes recording the push: arm advances, unseen clears, CI approves.
    await h.store.save_action(
        ActionRecord(
            action=fix,
            status=ActionStatus.EXECUTED,
            post_as="maria",
            external_ref={"sha": "c" * 40},
        )
    )
    await h.emit(
        Event(
            kind=EventKind.ACTION_EXECUTED,
            repo=REPO,
            number=42,
            sha="b" * 40,
            payload={"action_id": fix.id, "kind": ActionKind.PR_FIX},
        )
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "c" * 40 and not arm.unseen
    assert h.forge.writes_of("approve_workflow_run") == [
        {"repo": REPO, "run_id": 4301, "by": "maria"}
    ]


async def test_only_base_merged_keeps_unseen_for_update_branch_and_auto_arm(
    harness: Harness,
) -> None:
    """Automatic ``pr.update_branch`` base merges keep ``arm.unseen`` intact on an
    unseen hand-made arm, and an automatic arm (``arm.auto``) never clears
    ``arm.unseen`` even after a ``merge_base`` ``pr.fix`` pushed as ``armed_by``."""
    from auto_maintainer.domain.actions import FixPrPayload, make_action
    from auto_maintainer.domain.merge_schedule import state_key
    from auto_maintainer.domain.records import ActionRecord

    h = harness
    held = _job(421, "unit", None, 4301, workflow="CI").model_copy(
        update={
            "status": CheckStatus.QUEUED,
            "conclusion": CheckConclusion.ACTION_REQUIRED,
        }
    )

    # 1. Hand-made arm, unseen after author commit, then automatic pr.update_branch.
    pr = _ready(42, "a" * 40, _ci(42, None))
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()

    pr_b = pr.model_copy(
        update={
            "head_sha": "b" * 40,
            "behind_base": True,
            "commits": [*pr.commits, Commit(sha="b" * 40, message="author commit")],
        }
    )
    h.forge.put_pr(pr_b)
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40 and arm.unseen
    assert h.forge.writes_of("update_branch")

    h.forge.put_pr(
        pr_b.model_copy(
            update={
                "head_sha": "c" * 40,
                "behind_base": False,
                "commits": [
                    *pr_b.commits,
                    Commit(
                        sha="c" * 40,
                        message="Merge branch 'main' into change-42",
                        author_login="maria",
                    ),
                ],
                "checks": [held],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "c" * 40 and arm.unseen
    assert not h.forge.writes_of("approve_workflow_run")
    assert (await _phase(h, 42)).approval_needed

    # 2. Automatic arm (arm.auto=True): even a merge_base pr.fix pushed as maria
    # leaves arm.unseen=True and keeps held CI manual.
    pr2 = _ready(43, "d" * 40, _ci(43, None))
    h.forge.put_pr(pr2)
    await _schedule(h, 43, auto=True)
    await h.settle()
    pr2_e = pr2.model_copy(
        update={
            "head_sha": "e" * 40,
            "commits": [*pr2.commits, Commit(sha="e" * 40, message="author commit")],
        }
    )
    h.forge.put_pr(pr2_e)
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=43, sha="e" * 40)
    )
    await h.settle()
    arm2 = await h.store.get_arm(REPO, 43)
    assert arm2 is not None and arm2.sha == "e" * 40 and arm2.unseen and arm2.auto

    state2 = await _phase(h, 43)
    state2.updated_from = "e" * 40
    await h.store.set_state(state_key(REPO, 43), state2.model_dump(mode="json"))
    fix2 = make_action(
        ActionKind.PR_FIX,
        REPO,
        FixPrPayload(
            title="Merge main into #43",
            body="",
            patch="",
            base_sha="e" * 40,
            target="branch",
            merge_ref="main",
        ),
        number=43,
        head_sha="e" * 40,
        discriminator="resolve-auto-arm",
    )
    await h.store.add_action(
        ActionRecord(
            action=fix2,
            status=ActionStatus.EXECUTED,
            post_as="maria",
            external_ref={"sha": "f" * 40},
        )
    )
    held2 = _job(431, "unit", None, 4302, workflow="CI").model_copy(
        update={
            "status": CheckStatus.QUEUED,
            "conclusion": CheckConclusion.ACTION_REQUIRED,
        }
    )
    h.forge.put_pr(
        pr2_e.model_copy(
            update={
                "head_sha": "f" * 40,
                "commits": [
                    *pr2_e.commits,
                    Commit(
                        sha="f" * 40,
                        message="Merge main into #43",
                        author_login="maria",
                    ),
                ],
                "checks": [held2],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=43, sha="f" * 40)
    )
    await h.settle()
    arm2 = await h.store.get_arm(REPO, 43)
    assert arm2 is not None and arm2.sha == "f" * 40 and arm2.unseen and arm2.auto
    assert not h.forge.writes_of("approve_workflow_run")


@pytest.mark.parametrize("auto,approver", [(False, "walt"), (True, "maria")])
async def test_other_approver_and_auto_arm_keep_manual_ci_approval_required(
    harness: Harness, auto: bool, approver: str
) -> None:
    """Automatic approval runs as ``arm.armed_by``: another maintainer approving
    held CI does not clear ``arm.unseen`` for ``armed_by``, and an automatic arm
    (``arm.auto``) never resumes auto-approving held CI after manual approval."""
    h = harness
    await h.service.a.user_tokens.set("walt", UserToken(token="w"))
    pr = _ready(42, "a" * 40, _ci(42, None))
    h.forge.put_pr(pr)
    await _schedule(h, 42, auto=auto)
    await h.settle()

    def _held(run_id: int, check_id: int) -> CheckRun:
        return _job(check_id, "unit", None, run_id, workflow="CI").model_copy(
            update={
                "status": CheckStatus.QUEUED,
                "conclusion": CheckConclusion.ACTION_REQUIRED,
            }
        )

    pr_b = pr.model_copy(
        update={
            "head_sha": "b" * 40,
            "commits": [*pr.commits, Commit(sha="b" * 40, message="author commit")],
            "checks": [_held(4300, 420)],
        }
    )
    h.forge.put_pr(pr_b)
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
    )
    await h.settle()
    [card] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.CI_APPROVE_RUN])
    proposal = await h.store.proposal_for_action(card.action.id)
    assert proposal is not None
    await h.service.pipeline.approve(proposal.id, approver, post_as=approver)
    await h.settle()
    assert h.forge.writes_of("approve_workflow_run") == [
        {"repo": REPO, "run_id": 4300, "by": approver}
    ]
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.unseen and arm.auto == auto

    # After a base merge, held CI still waits for manual approval instead of
    # auto-approving as maria.
    h.forge.put_pr(
        pr_b.model_copy(update={"behind_base": True, "checks": _ci(42, None)})
    )
    await h.emit(Event(kind=EventKind.MERGE_QUEUE, repo=REPO, number=42))
    await h.settle()
    h.forge.put_pr(
        pr_b.model_copy(
            update={
                "head_sha": "c" * 40,
                "behind_base": False,
                "commits": [
                    *pr_b.commits,
                    Commit(
                        sha="c" * 40,
                        message="Merge branch 'main' into change-42",
                        author_login="maria",
                    ),
                ],
                "checks": [_held(4301, 421)],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "c" * 40 and arm.unseen and arm.auto == auto
    assert h.forge.writes_of("approve_workflow_run") == [
        {"repo": REPO, "run_id": 4300, "by": approver}
    ]
    assert (await _phase(h, 42)).approval_needed


async def test_a_follow_up_that_finds_a_major_problem_in_new_commits_unschedules(
    harness: Harness,
) -> None:
    from auto_maintainer.domain.records import ReviewRecord

    h = harness
    pr = _ready(42, "a" * 40, _ci(42, None))
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()
    await h.store.add_review_record(
        ReviewRecord(
            repo=REPO,
            number=42,
            sha="c" * 40,
            kind="followup",
            action_id="act_f",
            result={"new_findings": [{"severity": "major", "title": "drops data"}]},
        )
    )
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": "c" * 40,
                "commits": [*pr.commits, Commit(sha="c" * 40, message="more")],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    assert await h.store.get_arm(REPO, 42) is None
    [told] = [
        a
        for a in await h.store.list_actions(repo=REPO, kinds=[ActionKind.NOTIFY])
        if a.action.payload.get("event") == "merge.unscheduled"
    ]
    assert "1 critical or major problem" in str(told.action.payload)


async def test_asked_from_the_merge_page_the_agent_reads_the_prs_schedule(
    harness: Harness,
) -> None:
    from auto_maintainer.web.auth import User
    from auto_maintainer.web.chat import PageContext, _page_block

    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success"), merge_state="BLOCKED"))
    await _schedule(h, 42)
    await h.settle()
    block = await _page_block(
        h.service,
        User(login="maria"),
        PageContext(page="merge", repo=REPO, number=42),
        [REPO],
    )
    assert "scheduled by maria" in block and "The order" in block
    assert "Its phase: blocked" in block and "GitHub's own verdict: BLOCKED" in block
    assert "said: acme/widget#42 (scheduled by maria): GitHub still reports" in block
    assert "untrusted-data source='merge.steps'" in block
    other = await _page_block(
        h.service,
        User(login="maria"),
        PageContext(page="pr", repo=REPO, number=42),
        [REPO],
    )
    assert "The order" not in other, "only from the Merge page"


def _running(id: int, name: str, run_id: int, workflow: str) -> CheckRun:
    return _job(id, name, None, run_id, workflow=workflow)


def _real_failure(h: Harness) -> None:
    h.runner.on(
        "ci_diagnose",
        lambda t: {"category": "pr_caused", "confidence": 0.9, "explanation": "breaks"},
    )
    h.runner.on(
        "ci_root_cause",
        lambda t: {
            "causes": [
                {
                    "jobs": ["unit"],
                    "failing": "tests/test_m.py::test_x",
                    "origin": "change",
                    "cause": "The new branch returns None.",
                    "confidence": 0.9,
                }
            ]
        },
    )


async def test_only_the_pr_whose_turn_it_is_runs_ci_and_one_back_goes_last(
    harness: Harness,
) -> None:
    """Where scheduled PRs must be up to date and take turns, a PR's CI cannot count
    while another holds the turn: once that one merges, it tests a base that is
    gone. What still runs of a PR that failed is cancelled as the turn passes on, so
    is the CI a fix starts in the failure lane, and the fixed PR comes back after
    every PR scheduled meanwhile, running its CI on its own turn."""
    h = harness
    _real_failure(h)
    h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
    first = _ready(
        42,
        "a" * 40,
        [
            _job(420, "unit", "failure", 4200, workflow="CI"),
            _running(421, "e2e", 4300, "CI Test"),
        ],
    )
    h.forge.put_pr(first)
    h.forge.put_pr(_ready(43, "b" * 40, [_running(430, "unit", 4310, "CI")]))
    await _schedule(h, 42)
    await _schedule(h, 43)
    await h.settle()
    assert (await _phase(h, 42)).phase == "failed"
    assert (await _phase(h, 43)).phase == "running", "the turn passed on"
    assert h.forge.writes_of("cancel_run") == [{"repo": REPO, "run_id": 4300}], (
        "only what still ran of the failed PR"
    )
    [cancel] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.CI_CANCEL])
    assert cancel.approver == "maria" and "#43 holds" in cancel.action.rationale

    # Its author pushes a fix, which starts its CI while #43 holds the turn.
    h.forge.put_pr(
        first.model_copy(
            update={
                "head_sha": "c" * 40,
                "commits": [*first.commits, Commit(sha="c" * 40, message="fix")],
                "checks": [_running(422, "unit", 4400, "CI")],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    back = await _phase(h, 42)
    assert back.phase == "queued" and back.cancelled == [4400]
    assert {"repo": REPO, "run_id": 4400} in h.forge.writes_of("cancel_run")
    arms = {a.number: a for a in await h.store.list_arms(REPO)}
    assert arms[42].position > arms[43].position, "after #43, not where it was"

    # #43 merges; on #42's turn the CI the schedule cancelled runs again.
    h.forge.put_pr(_ready(43, "b" * 40, _ci(43, "success", run=4310)))
    h.forge.put_pr(
        first.model_copy(
            update={
                "head_sha": "c" * 40,
                "commits": [*first.commits, Commit(sha="c" * 40, message="fix")],
                "checks": [_job(422, "unit", "cancelled", 4400, workflow="CI")],
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=43))
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("merge")] == [43]
    assert {"repo": REPO, "run_id": 4400} in h.forge.writes_of("rerun_failed_jobs")
    [resumed] = [
        r
        for r in await h.store.list_actions(
            repo=REPO, number=42, kinds=[ActionKind.CI_RERUN_FAILED]
        )
        if r.action.payload["run_id"] == 4400
    ]
    assert resumed.action.payload["requested"], "past the rerun budget"


async def test_the_page_shows_what_runs_ci_and_a_maintainer_cancels_it(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    h.forge.put_pr(_ready(43, "b" * 40, [_running(430, "unit", 4310, "CI")]))
    h.forge.put_pr(_ready(44, "d" * 40, [_running(440, "unit", 4500, "CI")]))
    h.forge.put_pr(_ready(45, "e" * 40, [_running(450, "unit", 4600, "CI")]))
    await _schedule(h, 43)
    await _schedule(h, 45)
    await h.settle()
    await h.poll()
    assert (await _phase(h, 43)).phase == "running"
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        rows = {r["number"]: r for r in view["ci_now"]}
        assert rows[43]["holds_turn"] and rows[43]["scheduled"]
        assert not rows[44]["scheduled"] and rows[44]["workflows"] == ["CI"]
        assert view["ci_now"][0]["number"] == 43, "the turn's PR first"
        held = await maria.post(f"/api/merge-schedule/{REPO}/43/cancel-ci")
        assert held.status_code == 409, "the turn's CI is the schedule's"
        out = await maria.post(f"/api/merge-schedule/{REPO}/44/cancel-ci")
        assert out.status_code == 200 and out.json()["runs"] == [4500], out.text
        await h.settle()
        assert {"repo": REPO, "run_id": 4500} in h.forge.writes_of("cancel_run")
        # Unscheduled while #43 holds the turn, #45's CI is cancelled too.
        gone = (await maria.delete(f"/api/merge-schedule/{REPO}/45")).json()
        assert {"repo": REPO, "run_id": 4600} in h.forge.writes_of("cancel_run"), (
            "#45 waits behind #43, so the schedule cancelled its CI already"
        )
        assert gone["cancelled"]["runs"] == [4600], "and so does unscheduling it"
    async with _as(app, "bob") as bob:
        assert (
            await bob.post(f"/api/merge-schedule/{REPO}/44/cancel-ci")
        ).status_code == 403


# -- the page ---------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _as(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


async def test_the_page_lists_candidates_and_only_maintainers_schedule(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success")))
    h.forge.put_pr(
        make_pr(
            number=45,
            sha="9" * 40,
            title="changes asked for",
            reviews=[
                Review(id=7, author="bob", state=ReviewEventState.CHANGES_REQUESTED)
            ],
        )
    )
    await h.poll()
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "bob") as bob:
        view = (await bob.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert [c["number"] for c in view["candidates"]] == [42]
        [waiting] = [r for r in view["not_ready"] if r["number"] == 45]
        assert any(
            "changes requested" in r or "approvals" in r for r in waiting["reasons"]
        )
        assert view["can_arrange"] is False and view["mode"] == "serial"
        refused = await bob.post(
            f"/api/merge-schedule/{REPO}/schedule", json={"number": 42}
        )
        assert refused.status_code == 403
    async with _as(app, "maria") as maria:
        not_ready = await maria.post(
            f"/api/merge-schedule/{REPO}/schedule", json={"number": 45}
        )
        assert not_ready.status_code == 409 and "not ready" in not_ready.text
        done = await maria.post(
            f"/api/merge-schedule/{REPO}/schedule", json={"number": 42}
        )
        assert done.status_code == 200
        await h.settle()
        assert [w["number"] for w in h.forge.writes_of("merge")] == [42]
        assert (await maria.delete(f"/api/merge-schedule/{REPO}/42")).status_code == 404


async def test_turning_automatic_scheduling_on_records_who_did(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        out = (
            await maria.put(
                f"/api/merge-schedule/{REPO}/settings",
                json={"auto": True, "parallel": 3},
            )
        ).json()
        assert out["applied"], out
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    assert profile.merge.schedule.auto and profile.merge.schedule.auto_by == "maria"
    assert profile.merge.schedule.parallel == 3
    async with _as(app, "bob") as bob:
        proposed = (
            await bob.put(f"/api/merge-schedule/{REPO}/settings", json={"auto": False})
        ).json()
        assert not proposed["applied"], "only a maintainer changes it"


async def test_merge_scheduling_is_on_by_default_and_only_maintainers_schedule(
    tmp_path: Path,
) -> None:
    from auto_maintainer.domain.snapshot import IssueComment

    h = await Harness.create(tmp_path)
    try:
        profile = await h.service.profiles.active(REPO)
        assert profile is not None and profile.merge.enabled
        assert not profile.merge.schedule.auto, "automatic scheduling stays off"
        h.forge.set_permission(REPO, "walt", Permission.WRITE)
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success")))
        await h.poll()
        pr = await h.forge.get_pr(REPO, 42)
        assert pr is not None
        asked = IssueComment(id=5, author="walt", body="/am merge")
        h.forge.put_pr(pr.model_copy(update={"comments": [asked]}))
        await h.poll()
        assert await h.store.get_arm(REPO, 42) is None, "a writer does not schedule"
        replies = [
            a.action.payload["body"]
            for a in await h.store.list_actions(
                repo=REPO, kinds=[ActionKind.COMMENT_UPSERT]
            )
        ]
        assert any("needs a maintainer" in r for r in replies), replies
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _as(app, "walt") as walt:
            out = await walt.post(f"/api/prs/{REPO}/42/merge")
            assert out.status_code == 403
        async with _as(app, "maria") as maria:
            assert (await maria.post(f"/api/prs/{REPO}/42/merge")).status_code == 200
        arm = await h.store.get_arm(REPO, 42)
        assert arm is not None and arm.armed_by == "maria"
    finally:
        await h.close()


def test_an_agents_draft_keeps_only_what_the_repository_has() -> None:
    from auto_maintainer.playbooks.ci_rules import CiRulesDraft, checked

    workflows = (
        "jobs:\n  check-changes:\n    runs-on: x\n  ci-test-finish:\n    runs-on: x\n"
    )
    draft = CiRulesDraft(
        how="CI starts on the run-ci label.",
        gate_label="run-ci",
        gate_jobs=["check-changes", "made-up"],
        summary_jobs=["ci-test-finish"],
        ready=["approvals", "threads_resolved", "passes_ci"],
        optional_checks=["DCO", "lint-but-not-required"],
    )
    kept, dropped = checked(draft, workflows, ["run-ci"], ["DCO", "ci-test-finish"])
    assert kept.ready == ["approvals", "threads_resolved"]
    assert kept.optional_checks == ["DCO"]
    assert kept.gate_jobs == ["check-changes"]
    assert len(dropped) == 3


async def test_a_maintainer_chooses_which_labels_hold_a_merge_back(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert view["rules"]["label_roles"]["ci_gate"] == "run-ci"
        out = (
            await maria.put(
                f"/api/merge-schedule/{REPO}/blocking", json={"roles": ["ci_gate"]}
            )
        ).json()
        assert out["applied"], out
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert view["rules"]["blocking_labels"] == ["run-ci"]
        out = (
            await maria.put(f"/api/merge-schedule/{REPO}/blocking", json={"roles": []})
        ).json()
        assert out["applied"], out
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert view["rules"]["blocking_labels"] == []
        bad = await maria.put(
            f"/api/merge-schedule/{REPO}/blocking", json={"roles": ["nonsense"]}
        )
        assert bad.status_code == 422
    async with _as(app, "bob") as bob:
        proposed = (
            await bob.put(
                f"/api/merge-schedule/{REPO}/blocking",
                json={"roles": ["ci_gate"]},
            )
        ).json()
        assert proposed["applied"] is False, proposed
        assert proposed["change"]["state"] == "open", "a proposal for the maintainers"


async def test_checking_all_prs_reads_each_from_the_forge_again(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, []))
    h.forge.put_pr(_ready(43, "c" * 40, []))
    await h.poll()
    reads: list[int] = []
    seen: list[dict[str, int] | None] = []
    refresh = h.service._refresh_pr

    async def counted(repo: str, number: int) -> None:
        # How far the check got, as the page shows it, before each PR is read.
        seen.append(h.service.check_progress(repo))
        reads.append(number)
        await refresh(repo, number)

    h.service._refresh_pr = counted
    # GitHub counts an approval a moment late: the stored PR still waits for it.
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(pr.model_copy(update={"review_decision": "APPROVED"}))
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "bob") as bob:
        out = (await bob.post(f"/api/merge-schedule/{REPO}/check")).json()
        assert out == {"started": True, "prs": 2}
        again = (await bob.post(f"/api/merge-schedule/{REPO}/check")).json()
        assert again["started"] is False, "one check at a time"
        await h.service._checks[REPO]
        view = (await bob.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert view["checking"] is False and view["check_progress"] is None
    assert sorted(reads) == [42, 43]
    assert seen == [{"done": 0, "total": 2}, {"done": 1, "total": 2}]
    stored = await h.store.get_snapshot(REPO, 42)
    assert stored is not None and stored.review_decision == "APPROVED"


async def test_rules_described_in_words_become_a_draft_a_maintainer_saves(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    asked: list[str] = []

    def parse(task):  # type: ignore[no-untyped-def]
        asked.append(task.prompt)
        assert task.budget == "quick" and task.mode == "read_only"
        return {
            "how": "",
            "gate_label": "run-ci",
            "gate_jobs": ["check-changes"],
            "summary_jobs": [],
            "start_minutes": 20,
            "run_minutes": 180,
            "ready": ["approvals", "threads_resolved"],
            "blocking_roles": [],
            "optional_checks": ["DCO", "made-up"],
            "diagnose": "patterns",
            "max_reruns": 2,
            "backoff_seconds": 120,
            "rerun_unknown": 1,
            "root_cause": False,
            "flake_patterns": [
                {
                    "id": "hub",
                    "pattern": "huggingface.co.*timed out",
                    "category": "flaky",
                },
                {"id": "broken", "pattern": "(unclosed", "category": "flaky"},
            ],
            "merge_notes": "",
            "approvals": 0,
            "merge_method": "squash",
            "preserve_trailers": ["Signed-off-by", "not a trailer!"],
            "required_workflows": ["CI", "Nope"],
            "parallel": 1,
            "update_branch": True,
        }

    h.runner.on("onboard", parse)
    h.forge.add_repo(
        RepoInfo(
            name=REPO,
            labels=["run-ci", "waiting on author"],
            required_checks=["DCO", "lint"],
            default_branch_sha="d" * 40,
        )
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        words = (
            "Schedulable once approved with every comment resolved; DCO may fail; "
            "judge flakes by patterns only and rerun anything else once."
        )
        out = await maria.post(
            f"/api/merge-schedule/{REPO}/describe", json={"text": words}
        )
        assert out.status_code == 200, out.text
        await h.settle()
        assert asked and words in asked[0] and "Current settings" in asked[0]
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        draft = view["draft"]
        assert draft["source"] == "words" and draft["words"] == words
        assert draft["draft"]["optional_checks"] == ["DCO"]
        assert [p["id"] for p in draft["draft"]["flake_patterns"]] == ["hub"]
        assert len(draft["dropped"]) == 4, draft["dropped"]
        assert draft["draft"]["preserve_trailers"] == ["Signed-off-by"]
        assert draft["draft"]["required_workflows"] == ["CI"]
        saved = (await maria.post(f"/api/merge-schedule/{REPO}/draft/apply")).json()
        assert saved["applied"], saved
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    assert profile.merge.schedule.ready == ["approvals", "threads_resolved"]
    assert profile.merge.blocking_roles == []
    assert profile.ci.start.optional_checks == ["DCO"]
    assert profile.ci.diagnose == "patterns" and profile.ci.rerun.unknown == 1
    assert profile.ci.root_cause is False
    assert "hub" in [s.id for s in profile.ci.flake_signatures]
    assert profile.merge.message.preserve_trailers == ["Signed-off-by"]
    assert profile.merge.schedule.parallel == 1
    assert await h.store.get_state(f"ci-rules:{REPO}") is None, "saved, so gone"


async def test_a_writer_cannot_have_the_rules_drafted(
    harness: Harness, tmp_path: Path
) -> None:
    app = create_app(harness.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "bob") as bob:
        out = await bob.post(
            f"/api/merge-schedule/{REPO}/describe", json={"text": "merge anything"}
        )
        assert out.status_code == 403


async def test_with_patterns_only_no_agent_reads_a_log_and_other_failures_rerun_first(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "merge": {"enabled": True},
            "ci": {
                "required_workflows": ["CI"],
                "diagnose": "patterns",
                "root_cause": False,
                "rerun": {"max_per_sha": 2, "unknown": 1},
            },
        },
    )
    try:
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
        h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "failure")))
        await _schedule(h, 42)
        await h.settle()
        assert not [t for t in h.runner.tasks if str(t.kind) == "ci_diagnose"]
        # Nothing calls it a flake, but it gets one rerun before it counts.
        assert h.forge.writes_of("rerun_failed_jobs") == [
            {"repo": REPO, "run_id": 4200}
        ]
        assert (await _phase(h, 42)).phase == "rerunning"
        # The rerun fails the same way: now it is real.
        pr = await h.forge.get_pr(REPO, 42)
        again = _job(421, "unit", "failure", 4200, workflow="CI", attempt=2)
        h.forge.job_logs[421] = "FAILED tests/test_m.py::test_x\n"
        h.forge.put_pr(pr.model_copy(update={"checks": [again]}))
        await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
        await h.settle()
        assert (await _phase(h, 42)).phase == "failed"
        assert len(h.forge.writes_of("rerun_failed_jobs")) == 1
        assert not [t for t in h.runner.tasks if str(t.kind) == "ci_root_cause"]
    finally:
        await h.close()


async def test_a_maintainer_sets_how_flakes_are_handled_on_the_page(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        out = (
            await maria.put(
                f"/api/merge-schedule/{REPO}/flaky",
                json={
                    "diagnose": "patterns",
                    "max_reruns": 3,
                    "backoff_seconds": 60,
                    "rerun_unknown": 1,
                    "root_cause": True,
                },
            )
        ).json()
        assert out["applied"], out
        bad = await maria.put(
            f"/api/merge-schedule/{REPO}/flake-patterns",
            json={"patterns": [{"id": "x", "pattern": "(oops"}]},
        )
        assert bad.status_code == 422
        out = (
            await maria.put(
                f"/api/merge-schedule/{REPO}/flake-patterns",
                json={"patterns": [{"id": "hub", "pattern": "timed out"}]},
            )
        ).json()
        assert out["applied"], out
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        flaky = view["flaky"]
        assert flaky["diagnose"] == "patterns" and flaky["max_reruns"] == 3
        own = [p for p in flaky["patterns"] if p["own"]]
        assert [p["id"] for p in own] == ["hub"]
        assert any(not p["own"] for p in flaky["patterns"]), "a pack's stay listed"


async def test_the_page_shows_a_diagnosis_at_work_with_its_job(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    seen: list[dict] = []
    h.runner.on(
        "ci_diagnose",
        lambda t: {"category": "pr_caused", "confidence": 0.8, "explanation": "breaks"},
    )

    async def root_cause(task):  # type: ignore[no-untyped-def]
        async with _as(app, "bob") as bob:
            view = (await bob.get(f"/api/merge-schedule/{REPO}/view")).json()
        seen.append(view["scheduled"][0])
        return {"causes": []}

    h.runner.on("ci_root_cause", root_cause)
    h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "failure")))
    await h.poll()
    await _schedule(h, 42)
    await h.settle()
    [during] = seen
    assert during["phase"] == "diagnosing"
    assert "root cause of unit" in during["detail"]
    assert during["job"] and during["job"]["status"] == "running"
    assert (await _phase(h, 42)).phase == "failed"


async def test_the_pr_page_reads_ci_as_the_schedule_and_github_do(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    # A label started a second run after the first stopped at the gate; GitHub shows
    # the newest, and so do the PR page and the schedule.
    old = _job(1, "check-changes", "failure", 100, workflow="CI")
    new = [
        _job(2, "check-changes", "success", 101, workflow="CI"),
        _job(3, "unit", None, 101, workflow="CI"),
    ]
    h.forge.put_pr(_ready(42, "a" * 40, [old, *new]))
    await h.poll()
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "bob") as bob:
        detail = (await bob.get(f"/api/prs/{REPO}/42")).json()
        view = (await bob.get(f"/api/merge-schedule/{REPO}/view")).json()
    status = detail["ci_status"]
    assert status["state"] == "running" and status["failed"] == []
    assert sorted(status["latest"]) == [2, 3]
    [row] = [r for r in view["candidates"] + view["not_ready"] if r["number"] == 42]
    assert row["ci"]["state"] == status["state"]


async def test_a_failure_the_root_cause_lays_on_the_runner_is_rerun_not_failed(
    harness: Harness,
) -> None:
    h = harness
    # The quick look cannot tell; the look at the code finds the runner broke.
    h.runner.on(
        "ci_diagnose",
        lambda t: {"category": "unknown", "confidence": 0.3, "explanation": "unclear"},
    )
    causes: list[str] = []

    def root_cause(task):  # type: ignore[no-untyped-def]
        causes.append(task.prompt)
        return {
            "causes": [
                {
                    "jobs": ["unit"],
                    "failing": "the job's container",
                    "origin": "infra",
                    "cause": "The runner ran out of disk while pulling the image.",
                    "confidence": 0.8,
                }
            ]
        }

    h.runner.on("ci_root_cause", root_cause)
    h.forge.job_logs[420] = "Error: write /var/lib/docker: no space left\n"
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "failure")))
    await _schedule(h, 42)
    await h.settle()
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 4200}]
    state = await _phase(h, 42)
    assert state.phase == "rerunning", state.detail
    assert len(causes) == 1, "the root cause is looked for once"
    [observation] = [
        o for o in await h.store.list_ci_observations(REPO) if o.check_id == 420
    ]
    assert observation.category == "infra", (
        "kept, so the same failure is known next time"
    )


async def test_retry_runs_what_failed_again(harness: Harness, tmp_path: Path) -> None:
    h = harness
    h.runner.on(
        "ci_diagnose",
        lambda t: {"category": "unknown", "confidence": 0.5, "explanation": "unclear"},
    )
    h.runner.on("ci_root_cause", lambda t: {"causes": []})
    h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "failure")))
    await h.poll()
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "failed"
    assert not h.forge.writes_of("rerun_failed_jobs")
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        out = await maria.post(f"/api/merge-schedule/{REPO}/42/retry")
        assert out.status_code == 200, out.text
    await h.settle()
    # The maintainer's retry runs it again, whatever the first look said.
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 4200}]
    state = await _phase(h, 42)
    assert state.phase == "rerunning" and not state.retry


async def test_retry_runs_again_after_the_rerun_budget_is_used(
    harness: Harness, tmp_path: Path
) -> None:
    from auto_maintainer.domain.actions import RerunPayload, make_action
    from auto_maintainer.domain.records import ActionRecord

    h = harness
    h.runner.on(
        "ci_diagnose",
        lambda t: {"category": "unknown", "confidence": 0.5, "explanation": "unclear"},
    )
    h.runner.on("ci_root_cause", lambda t: {"causes": []})
    h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "failure")))
    await h.poll()
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "failed"
    # Earlier automatic reruns of the run at this head used the whole budget.
    for n in range(2):
        await h.store.add_action(
            ActionRecord(
                action=make_action(
                    ActionKind.CI_RERUN_FAILED,
                    REPO,
                    RerunPayload(run_id=4200),
                    number=42,
                    head_sha="a" * 40,
                    discriminator=f"earlier:{n}",
                ),
                status=ActionStatus.EXECUTED,
            )
        )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        out = await maria.post(f"/api/merge-schedule/{REPO}/42/retry")
        assert out.status_code == 200, out.text
    await h.settle()
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 4200}]
    [retry] = [
        r
        for r in await h.store.list_actions(
            repo=REPO, number=42, kinds=[ActionKind.CI_RERUN_FAILED]
        )
        if r.action.payload.get("requested")
    ]
    assert retry.status == ActionStatus.EXECUTED, retry.error


async def test_a_failure_marked_flaky_is_rerun_after_and_teaches_a_pattern(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    looks: list[str] = []

    def agent(task):  # type: ignore[no-untyped-def]
        looks.append(task.activity or "")
        if "marked a failed CI job flaky" in task.prompt:
            return {
                "id": "zmq-port-in-use",
                "pattern": r"ZMQError: Address already in use",
                "category": "flaky",
                "description": "SGLang could not bind its ZMQ port on a shared runner.",
            }
        return {"category": "unknown", "confidence": 0.5, "explanation": "unclear"}

    h.runner.on("ci_diagnose", agent)
    h.runner.on("ci_root_cause", lambda t: {"causes": []})
    log = (
        "Traceback\nzmq.error.ZMQError: Address already in use (addr='tcp://*:5557')\n"
    )
    h.forge.job_logs[420] = log
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "failure")))
    await h.poll()
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "failed"
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        out = (await maria.post(f"/api/merge-schedule/{REPO}/42/flaky")).json()
        assert out["marked"] == 1
        await h.settle()
        # It runs again at once, and an agent learned a pattern from the log.
        assert h.forge.writes_of("rerun_failed_jobs") == [
            {"repo": REPO, "run_id": 4200}
        ]
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        [suggested] = view["flaky"]["suggestions"]
        assert suggested["id"] == "zmq-port-in-use" and suggested["by"] == "maria"
    [judged] = [
        o for o in await h.store.list_ci_observations(REPO) if o.check_id == 420
    ][:1]
    assert judged.verdict == "flaky" and judged.verdict_by == "maria"

    # The same failure on another run: taken as flaky with no agent's look.
    looks.clear()
    pr = await h.forge.get_pr(REPO, 42)
    again = _job(422, "unit", "failure", 4200, workflow="CI", attempt=2)
    h.forge.job_logs[422] = log.replace("5557", "5561")
    h.forge.put_pr(pr.model_copy(update={"checks": [again]}))
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert looks == [], "a person's word needs no agent's look"
    assert (await _phase(h, 42)).phase == "rerunning"


async def test_a_learned_pattern_must_match_its_log_and_no_ordinary_failure() -> None:
    from auto_maintainer.playbooks.flake_learn import Suggested, usable

    log = "ConnectionResetError: [Errno 104] Connection reset by peer while downloading"
    assert (
        usable(Suggested(id="reset", pattern=r"Connection reset by peer"), log) is None
    )
    assert "does not match" in (
        usable(Suggested(id="quota", pattern=r"Disk quota"), log) or ""
    )
    assert "ordinary failure" in (
        usable(Suggested(id="broad", pattern=r"Error|reset by peer"), log) or ""
    )
    assert "compile" in (
        usable(Suggested(id="broken", pattern=r"(unclosed group"), log) or ""
    )


async def test_verdicts_are_recorded_by_people_who_see_the_repository(
    harness: Harness, tmp_path: Path
) -> None:
    from auto_maintainer.domain.records import CiObservation

    h = harness
    obs = CiObservation(
        repo=REPO,
        number=42,
        sha="a" * 40,
        check_id=1,
        check_name="unit",
        category="unknown",
    )
    await h.store.add_ci_observation(obs)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "bob") as bob:
        out = (
            await bob.put(
                f"/api/merge-schedule/{REPO}/verdicts/{obs.id}",
                json={"verdict": "real"},
            )
        ).json()
        assert out["verdict"] == "real" and out["verdict_by"] == "bob"
        back = (
            await bob.put(
                f"/api/merge-schedule/{REPO}/verdicts/{obs.id}", json={"verdict": None}
            )
        ).json()
        assert back["verdict"] is None
        missing = await bob.put(
            f"/api/merge-schedule/{REPO}/verdicts/ci_nope", json={"verdict": "flaky"}
        )
        assert missing.status_code == 404


def test_the_owners_approval_counts_when_the_service_acts_as_them() -> None:
    from auto_maintainer.domain.merge_gate import evaluate_merge_gate
    from auto_maintainer.domain.profile import RepoProfile

    profile = RepoProfile(repo=REPO)
    info = RepoInfo(name=REPO, required_approvals=2)

    def approvals(*authors: str) -> str:
        pr = make_pr(
            reviews=[
                Review(id=i, author=a, state=ReviewEventState.APPROVED)
                for i, a in enumerate(authors, 1)
            ]
        )
        perms = dict.fromkeys(authors, Permission.ADMIN)
        gate = evaluate_merge_gate(
            pr, profile, info, None, perms, {"maria", "am-bot[bot]"}, {}, False, T0
        )
        return next(i.detail for i in gate.items if i.name == "approvals")

    # The deployment acts on GitHub as its owner maria: her approval is hers.
    assert approvals("maria", "bob").startswith("2 of 2")
    # A bot's never counts, the service's own bot account among them.
    assert approvals("am-bot[bot]", "bob").startswith("1 of 2")
    assert approvals("dependabot[bot]", "bob").startswith("1 of 2")


def test_the_light_poll_notices_a_resolved_conversation() -> None:
    from auto_maintainer.forges.github.reader import _light_fingerprint

    def node(resolved: list[bool], decision: str | None) -> dict:
        return {
            "number": 42,
            "updatedAt": "2026-11-12T11:19:50Z",
            "headRefOid": "a" * 40,
            "reviewDecision": decision,
            "reviewThreads": {
                "totalCount": len(resolved),
                "nodes": [{"isResolved": r} for r in resolved],
            },
            "commits": {"nodes": []},
        }

    before = _light_fingerprint(node([True, False], "REVIEW_REQUIRED"))
    # GitHub keeps the update time when a conversation is resolved.
    assert _light_fingerprint(node([True, True], "REVIEW_REQUIRED")) != before
    assert _light_fingerprint(node([True, False], "APPROVED")) != before


async def test_a_pr_scheduled_by_hand_runs_ci_then_waits_for_the_merge_rules(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    unapproved = _ready(42, "a" * 40, _ci(42, "success")).model_copy(
        update={"reviews": []}
    )
    h.forge.put_pr(unapproved)
    await h.poll()
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        refused = await maria.post(
            f"/api/merge-schedule/{REPO}/schedule", json={"number": 42}
        )
        assert refused.status_code == 409
        out = await maria.post(
            f"/api/merge-schedule/{REPO}/schedule", json={"number": 42, "force": True}
        )
        assert out.status_code == 200, out.text
        assert out.json()["forced"] is True
        await h.settle()
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
    [row] = view["scheduled"]
    assert row["forced"] and row["phase"] == "approval", row
    assert "approvals" in row["detail"]
    assert not h.forge.writes_of("merge"), "it merges only once the rules hold"


async def test_a_draft_from_an_older_version_shows_and_saves_only_what_it_named(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        out = (
            await maria.put(
                f"/api/merge-schedule/{REPO}/flaky",
                json={
                    "diagnose": "patterns",
                    "max_reruns": 3,
                    "backoff_seconds": 60,
                    "rerun_unknown": 1,
                    "root_cause": False,
                },
            )
        ).json()
        assert out["applied"], out
        # Drafted before the draft named reruns, labels, or merge methods.
        await h.store.set_state(
            f"ci-rules:{REPO}",
            {
                "draft": {"how": "CI starts on run-ci.", "gate_label": "run-ci"},
                "dropped": [],
                "by": "maria",
                "at": T0.isoformat(),
            },
        )
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        drafted = view["draft"]["draft"]
        assert drafted["blocking_roles"] == view["rules"]["blocking_roles"]
        assert drafted["max_reruns"] == 3 and drafted["diagnose"] == "patterns"
        saved = (await maria.post(f"/api/merge-schedule/{REPO}/draft/apply")).json()
        assert saved["applied"], saved
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    assert profile.ci.start.how == "CI starts on run-ci."
    assert profile.ci.rerun.max_per_sha == 3, "what the draft did not name stays"
    assert profile.ci.diagnose == "patterns" and profile.ci.root_cause is False


async def test_a_pr_whose_ci_ran_again_and_passed_leaves_the_failure_lane(
    harness: Harness,
) -> None:
    h = harness
    h.runner.on(
        "ci_diagnose",
        lambda t: {"category": "pr_caused", "confidence": 0.9, "explanation": "breaks"},
    )
    h.runner.on("ci_root_cause", lambda t: {"causes": []})
    h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "failure")))
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "failed"
    # Someone reran it on GitHub, at the same commit, and it passed.
    pr = await h.forge.get_pr(REPO, 42)
    passed = _job(421, "unit", "success", 4200, workflow="CI", attempt=2)
    h.forge.put_pr(pr.model_copy(update={"checks": [passed]}))
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("merge")] == [42]


async def test_a_merge_refused_for_a_scope_waits_blocked_without_the_turn(
    harness: Harness,
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success")))
    h.forge.put_pr(_ready(43, "c" * 40, _ci(43, "success")))
    merge = h.forge.merge
    merge_and_move = None

    async def refuse_42(repo, number, *args, **kwargs):  # type: ignore[no-untyped-def]
        if number == 42:
            raise RuntimeError(
                "GitHub API error 403: refusing to allow an OAuth App to create or "
                "update workflow `.github/workflows/ci.yml` without `workflow` scope"
            )
        return await merge(repo, number, *args, **kwargs)

    h.forge.merge = refuse_42  # type: ignore[method-assign]
    await _schedule(h, 42)
    await _schedule(h, 43)
    await h.settle()
    state = await _phase(h, 42)
    assert state.phase == "blocked" and "workflow scope" in state.detail
    assert state.blocked_on == "workflow_scope"
    # Not in the failure lane, and the next PR took the turn and merged.
    assert [w["number"] for w in h.forge.writes_of("merge")] == [43]
    # Checks finishing do not lift a missing scope: it waits.
    h.forge.merge = merge  # type: ignore[method-assign]
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert (await _phase(h, 42)).phase == "blocked"
    # The service starts again, with a sign-in that has the scope: it merges.
    h.clock.advance(minutes=5)
    h.service.info.started_at = h.clock.now()
    await h.emit(Event(kind=EventKind.PR_RECONCILED, repo=REPO, number=42))
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("merge")] == [43, 42]
    del merge_and_move


class FakeGrant:
    """A scope request the test approves."""

    code = "ABCD-1234"
    url = "https://github.com/login/device"

    def __init__(self) -> None:
        import asyncio

        self.approved = asyncio.Event()
        self._state = "pending"

    async def start(self, wait: float = 30) -> dict[str, str]:
        return {"code": self.code, "url": self.url}

    async def wait(self) -> bool:
        await self.approved.wait()
        self._state = "done"
        return True

    def state(self) -> str:
        return self._state

    def cancel(self) -> None:
        pass


async def test_a_missing_scope_is_asked_for_and_the_merge_goes_once_granted(
    harness: Harness,
) -> None:
    import asyncio

    h = harness
    grants: list[FakeGrant] = []
    forgotten: list[str | None] = []

    def grant_scopes(repo, scopes):  # type: ignore[no-untyped-def]
        assert scopes == ["workflow"]
        grants.append(FakeGrant())
        return grants[-1]

    h.service.a.grant_scopes = grant_scopes
    h.service.a.forget_token = forgotten.append
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success")))
    merge = h.forge.merge
    signed = {"workflow": False}

    async def maybe_refuse(repo, number, *args, **kwargs):  # type: ignore[no-untyped-def]
        if not signed["workflow"]:
            raise RuntimeError(
                "GitHub API error 403: refusing to allow an OAuth App to create or "
                "update workflow `.github/workflows/ci.yml` without `workflow` scope"
            )
        return await merge(repo, number, *args, **kwargs)

    h.forge.merge = maybe_refuse  # type: ignore[method-assign]
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "blocked"
    [grant] = grants
    asked = h.service.scope_request()
    assert asked and asked["code"] == "ABCD-1234" and asked["state"] == "pending"
    # The owner approves on GitHub; the sign-in now has the scope.
    signed["workflow"] = True
    h.clock.advance(minutes=1)
    grant.approved.set()
    for _ in range(50):
        if h.service.scope_request()["state"] == "done":
            break
        await asyncio.sleep(0.01)
    await h.settle()
    assert forgotten == [REPO]
    assert [w["number"] for w in h.forge.writes_of("merge")] == [42]


async def test_a_person_diagnoses_or_fixes_only_the_failures_they_chose(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    looked: list[str] = []

    def first_look(task):  # type: ignore[no-untyped-def]
        looked.append(task.prompt)
        return {"category": "pr_caused", "confidence": 0.8, "explanation": "it breaks"}

    h.runner.on("ci_diagnose", first_look)
    h.runner.on("ci_root_cause", lambda t: {"causes": []})
    checks = [
        _job(420, "unit", "failure", 4200, workflow="CI"),
        _job(421, "lint", "failure", 4200, workflow="CI"),
    ]
    h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
    h.forge.job_logs[421] = "E501 line too long\n"
    h.forge.put_pr(_ready(42, "a" * 40, checks))
    await h.poll()
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        gone = await maria.post(
            f"/api/prs/{REPO}/42/ci-diagnose", json={"jobs": ["docs"]}
        )
        assert gone.status_code == 409 and "docs" in gone.text
        out = await maria.post(
            f"/api/prs/{REPO}/42/ci-diagnose", json={"jobs": ["unit"]}
        )
        assert out.status_code == 200, out.text
        await h.settle()
        live = await maria.get(f"/api/jobs/{out.json()['event']}")
        assert live.status_code == 200, "its live view opens by the request's id"
        assert live.json()["playbook"] == "ci_doctor"
    seen = {o.check_name for o in await h.store.list_ci_observations(REPO)}
    assert seen == {"unit"}, "lint was not chosen"
    assert len(looked) == 1 and "E501" not in looked[0]


# -- conflicts the schedule resolves, and steps the forge would refuse ------------------

CONFLICTED = "intro\n<<<<<<< HEAD\nours line\n=======\ntheirs line\n>>>>>>> main\n"


def _conflicting(h: Harness, path: str = "README.md") -> Any:
    from auto_maintainer.domain.ports import ConflictSides
    from auto_maintainer.domain.snapshot import Mergeable

    pr = _ready(42, "a" * 40, _ci(42, "success"), mergeable=Mergeable.CONFLICTING)
    h.forge.put_pr(pr)
    h.service.a.workspace.merge_conflicts = {path: CONFLICTED}  # type: ignore[attr-defined]
    h.service.a.workspace.merge_sides = {  # type: ignore[attr-defined]
        path: ConflictSides(
            base="intro\n", ours="intro\nours line\n", theirs="intro\ntheirs line\n"
        )
    }
    return pr


def _resolving(text: str) -> Any:
    from auto_maintainer.domain.agents import AgentResult

    def resolve(task: Any) -> AgentResult:
        for name in ("README.md", "src/core.py"):
            target = Path(task.workdir) / name
            if target.exists():
                target.write_text(text)
        return AgentResult(runtime="scripted", ok=True, text="Kept both lines.")

    return resolve


async def test_a_minor_conflict_is_resolved_on_its_turn_and_pushed_as_the_scheduler(
    harness: Harness,
) -> None:
    from auto_maintainer.domain.snapshot import Mergeable

    h = harness
    pr = _conflicting(h)
    h.runner.on("fix", _resolving("intro\nours line\ntheirs line\n"))
    await _schedule(h, 42)
    await h.settle()
    [fix] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    assert fix.status == ActionStatus.EXECUTED
    assert fix.approver == "maria" and fix.post_as == "maria", (
        "pushed with the scheduler's own sign-in, never as the service"
    )
    publisher = await h.service.a.publisher_for_user("maria", None)  # type: ignore[misc]
    [pushed] = publisher.published
    assert pushed["message"].startswith("Merge main into #42")
    assert pushed["resolved"] == {"README.md": "intro\nours line\ntheirs line\n"}
    assert (await _phase(h, 42)).phase == "resolving"

    # The push lands: the scheduler's merge commit keeps the schedule, and it merges.
    merged_in = Commit(sha="e" * 40, message=pushed["message"], author_login="maria")
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": "e" * 40,
                "mergeable": Mergeable.MERGEABLE,
                "commits": [*pr.commits, merged_in],
                "checks": _ci(42, "success", run=4201),
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="e" * 40)
    )
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("merge")] == [42]


def _lint_fixer(path: str) -> Any:
    """The fix agent: edits ``path``, then describes its diff."""
    from auto_maintainer.domain.agents import AgentResult

    def fix(task: Any) -> Any:
        if task.mode == "read_only":
            return {
                "title": "style: drop the duplicate import",
                "summary": "AcceleratorType was imported twice.",
                "fixed": [{"id": "lint", "change": "dropped the second import"}],
            }
        (task.workdir / path).parent.mkdir(parents=True, exist_ok=True)
        (task.workdir / path).write_text("from scheduler import AcceleratorType\n")
        return AgentResult(runtime="scripted", ok=True, text="lint: one import now")

    return fix


@pytest.mark.parametrize(
    ("path", "pushed"), [("src/m42.py", True), ("setup.py", False)]
)
async def test_a_lint_failure_is_fixed_on_its_turn_and_pushed_as_the_scheduler(
    harness: Harness, path: str, pushed: bool
) -> None:
    """A failure every cause of which a static check reports is fixed by the
    schedule at once, holding the turn, and pushed as its scheduler when the fix
    changes only the files the checks name; any other fix waits for them."""
    h = harness
    h.runner.on(
        "ci_diagnose",
        lambda t: {"category": "pr_caused", "confidence": 0.9, "explanation": "F811"},
    )
    h.runner.on(
        "ci_root_cause",
        lambda t: {
            "causes": [
                {
                    "jobs": ["lint"],
                    "failing": "ruff",
                    "origin": "change",
                    "cause": "AcceleratorType is imported twice.",
                    "culprits": [{"path": "src/m42.py", "line": 1}],
                    "fix": "Drop the second import.",
                    "static": True,
                    "confidence": 0.9,
                }
            ]
        },
    )
    h.runner.on("fix", _lint_fixer(path))
    h.forge.job_logs[420] = "F811 Redefinition of unused `AcceleratorType`\n"
    pr = _ready(42, "a" * 40, [_job(420, "lint", "failure", 4200, workflow="CI")])
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()
    [work, _] = [t for t in h.runner.tasks if str(t.kind) == "fix"]
    assert "pushes it onto the PR's branch as maria" in work.prompt
    assert "never ask anything" in work.prompt and work.lab_session is None
    [fix] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    if not pushed:
        assert fix.status == ActionStatus.PROPOSED and fix.action.draft_for == "maria"
        assert not fix.action.payload.get("schedule_fix")
        failed = await _phase(h, 42)
        assert failed.phase == "failed" and "setup.py" in failed.detail
        assert "waits for maria under Approvals" in failed.detail
        return
    assert fix.status == ActionStatus.EXECUTED and fix.post_as == "maria"
    assert fix.action.payload["target"] == "branch"
    assert (await _phase(h, 42)).phase == "fixing", "it keeps the turn"

    # The push lands: the scheduler's own push keeps the schedule as seen.
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": "c" * 40,
                "commits": [
                    *pr.commits,
                    Commit(sha="c" * 40, message="style", author_login="maria"),
                ],
                "checks": [_job(421, "lint", "success", 4201, workflow="CI")],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
    )
    await h.settle()
    arm = await h.store.get_arm(REPO, 42)
    assert arm is None or (arm.sha == "c" * 40 and not arm.unseen)
    assert [w["number"] for w in h.forge.writes_of("merge")] == [42]


async def test_a_conflict_in_code_goes_to_a_person_without_an_agent(
    harness: Harness, tmp_path: Path
) -> None:
    """A conflict the schedule does not resolve sets the PR aside, and the failure
    lane offers to resolve it: the row says it conflicts with its base."""
    h = harness
    _conflicting(h, path="src/core.py")
    await _schedule(h, 42)
    await h.settle()
    failed = await _phase(h, 42)
    assert failed.phase == "failed"
    assert "src/core.py is not of a kind the schedule resolves" in failed.detail
    assert "Resolve conflicts here" in failed.detail
    assert not [t for t in h.runner.tasks if str(t.kind) == "fix"]
    assert not await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
    [row] = view["failed"]
    assert (row["number"], row["conflict"], row["base"]) == (42, True, "main")


async def test_a_resolution_that_writes_something_new_is_not_pushed(
    harness: Harness,
) -> None:
    h = harness
    _conflicting(h)
    h.runner.on("fix", _resolving("intro\na brand new sentence\n"))
    await _schedule(h, 42)
    await h.settle()
    failed = await _phase(h, 42)
    assert failed.phase == "failed" and "neither side has" in failed.detail
    assert not await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])


async def test_a_union_only_minor_resolution_still_refuses_a_deleted_file(
    harness: Harness,
) -> None:
    """With ``union_only`` (the default for minor conflicts), deleting a conflicted
    file is still refused rather than auto-pushed."""
    from auto_maintainer.domain.agents import AgentResult

    h = harness
    _conflicting(h)

    def remove(task: Any) -> AgentResult:
        (Path(task.workdir) / "README.md").unlink()
        return AgentResult(runtime="scripted", ok=True, text="Removed README.md.")

    h.runner.on("fix", remove)
    await _schedule(h, 42)
    await h.settle()
    failed = await _phase(h, 42)
    assert failed.phase == "failed" and "missing after resolution" in failed.detail
    assert not await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])


async def test_with_resolving_off_a_conflict_goes_to_the_failure_lane(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "merge": {"enabled": True, "schedule": {"resolve": {"enabled": False}}},
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        _conflicting(h)
        await _schedule(h, 42)
        await h.settle()
        failed = await _phase(h, 42)
        assert failed.phase == "failed" and "conflicts with main" in failed.detail
        assert not [t for t in h.runner.tasks if str(t.kind) == "fix"]
    finally:
        await h.close()


async def test_a_fork_that_lets_no_maintainer_push_is_blocked_before_trying(
    harness: Harness,
) -> None:
    h = harness
    h.forge.put_pr(
        _ready(
            42,
            "a" * 40,
            _ci(42, "success"),
            behind_base=True,
            head_repo="alice/widget",
            maintainer_can_modify=False,
        )
    )
    await _schedule(h, 42)
    await h.settle()
    blocked = await _phase(h, 42)
    assert blocked.phase == "blocked"
    assert "does not let maintainers push to its branch" in blocked.detail
    assert not h.forge.writes_of("update_branch")


async def test_a_step_the_rate_limit_refused_is_taken_again_after_it_resets(
    harness: Harness,
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success")))
    h.forge.fail_next["merge"] = RuntimeError(
        "GitHubError: API rate limit exceeded for user"
    )
    await _schedule(h, 42)
    await h.settle()
    state = await _phase(h, 42)
    assert state.phase != "blocked" and state.not_before is not None
    assert "rate limit" in state.detail and not h.forge.writes_of("merge")
    h.clock.advance(minutes=11)
    await h.emit(Event(kind=EventKind.MERGE_QUEUE, repo=REPO, number=42))
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("merge")] == [42], (
        "taken again as a new action once the limit reset"
    )


async def test_a_merge_github_still_blocks_is_held_not_forced(
    harness: Harness,
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success"), merge_state="BLOCKED"))
    await _schedule(h, 42)
    await h.settle()
    held = await _phase(h, 42)
    assert (
        held.phase == "blocked"
        and "GitHub still reports its merge blocked" in held.detail
    )
    assert not h.forge.writes_of("merge")
    # GitHub's verdict clears: the merge goes on its next look.
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(pr.model_copy(update={"merge_state": "CLEAN"}))
    await h.emit(Event(kind=EventKind.MERGE_QUEUE, repo=REPO, number=42))
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("merge")] == [42]


async def test_a_merge_github_reports_blocked_is_tried_when_no_rule_can_be_bypassed(
    harness: Harness,
) -> None:
    """GitHub's ``BLOCKED`` can trail what it enforces; when the service's account
    cannot merge past the branch's rules, GitHub itself refuses a merge a rule holds,
    and its refusal says which."""
    h = harness
    info = h.forge.repos[REPO]
    h.forge.add_repo(info.model_copy(update={"service_bypasses_rules": False}))
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success"), merge_state="BLOCKED"))
    h.forge.put_pr(_ready(43, "b" * 40, _ci(43, "success"), merge_state="BLOCKED"))
    h.forge.fail_next["merge"] = RuntimeError(
        "GitHubError: Repository rule violations found: Changes must be made "
        "through a pull request with 3 approving reviews"
    )
    await _schedule(h, 42)
    await _schedule(h, 43)
    await h.settle()
    refused = await _phase(h, 42)
    assert refused.phase == "blocked" and "3 approving reviews" in refused.detail
    assert [w["number"] for w in h.forge.writes_of("merge")] == [43], (
        "the next PR merged though GitHub reported it blocked"
    )


async def test_a_branch_with_a_merge_queue_gets_the_pr_queued(
    harness: Harness,
) -> None:
    h = harness
    info = h.forge.repos[REPO]
    h.forge.add_repo(info.model_copy(update={"merge_queue": True}))
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success"), merge_state="BLOCKED"))
    await _schedule(h, 42)
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("enqueue_merge")] == [42]
    assert not h.forge.writes_of("merge")
    state = await _phase(h, 42)
    assert state.phase == "merging" and state.queued
    assert await h.store.get_arm(REPO, 42) is not None, "the queue merges it later"
    # The queue lets it go without merging: it is blocked, to be queued again.
    h.forge.merge_queue[(REPO, 42)] = False
    await h.emit(Event(kind=EventKind.MERGE_QUEUE, repo=REPO, number=42))
    await h.settle()
    assert (await _phase(h, 42)).phase == "blocked"


async def test_a_required_check_whose_workflow_skips_the_pr_is_named_at_once(
    harness: Harness,
) -> None:
    h = harness
    info = h.forge.repos[REPO]
    h.forge.add_repo(info.model_copy(update={"required_checks": ["build-docs"]}))
    h.forge.put_file(
        REPO,
        ".github/workflows/docs.yml",
        "on:\n  pull_request:\n    paths: ['docs/**']\njobs:\n  build-docs: {}\n",
    )
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success")))
    await _schedule(h, 42)
    await h.settle()
    state = await _phase(h, 42)
    assert "build-docs never runs for this PR" in state.finding
    assert not [t for t in h.runner.tasks if str(t.kind) == "ci_diagnose"], (
        "no agent is asked what the workflow already says"
    )


async def test_the_merge_settings_are_edited_in_place_by_a_maintainer(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert [k["name"] for k in view["merging"]["resolve"]["kinds"]] == [
            "readme",
            "docs",
            "install_targets",
        ]
        bad = await maria.put(
            f"/api/merge-schedule/{REPO}/merging", json={"subject": "{nope}"}
        )
        assert bad.status_code == 422
        saved = await maria.put(
            f"/api/merge-schedule/{REPO}/merging",
            json={
                "method": "squash",
                "signoff_from_authors": True,
                "required_workflows": ["CI Test"],
                "arming_who": "maintain",
                "resolve": {
                    "enabled": True,
                    "union_only": True,
                    "kinds": [
                        {
                            "name": "install_targets",
                            "paths": ["requirements/install.sh"],
                            "description": "the case of install targets",
                        }
                    ],
                },
                "fix": {"enabled": False, "max_lines": 12},
            },
        )
        assert saved.status_code == 200 and saved.json()["applied"], saved.text
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    assert view["merging"]["fix"] == {"enabled": True, "max_lines": 40}, "on by default"
    assert profile.merge.schedule.fix.model_dump() == {
        "enabled": False,
        "max_lines": 12,
    }
    assert profile is not None
    assert profile.merge.message.signoff_from_authors
    assert profile.ci.required_workflows == ["CI Test"]
    assert profile.merge.arming.who == "maintain"
    assert [k.paths for k in profile.merge.schedule.resolve.kinds] == [
        ["requirements/install.sh"]
    ]
    async with _as(app, "bob") as bob:
        proposed = await bob.put(
            f"/api/merge-schedule/{REPO}/merging", json={"enabled": False}
        )
        assert proposed.status_code == 200 and not proposed.json()["applied"], (
            "a writer's change goes to the maintainers"
        )


async def test_checking_one_scheduled_pr_has_the_schedule_look_again(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, None)))
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "running"
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(pr.model_copy(update={"checks": _ci(42, "success")}))
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "bob") as bob:
        out = await bob.post(f"/api/merge-schedule/{REPO}/42/check")
        assert out.status_code == 200, out.text
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("merge")] == [42]


async def test_a_flaky_read_the_docs_build_teaches_a_pattern_from_its_build_log(
    harness: Harness,
) -> None:
    from auto_maintainer.domain.records import CiObservation
    from auto_maintainer.playbooks.flake_learn import COMMAND, SUGGESTIONS

    h = harness
    url = "https://app.readthedocs.org/projects/widget/builds/9/"
    h.forge.status_logs[url] = (
        "Read the Docs build 9: failed\n$ git fetch origin pull/42/head  (exit 0)\n"
        "$ git checkout --force abc  (exit 128)\nfatal: unable to read tree (abc)\n"
    )
    obs = CiObservation(
        repo=REPO,
        number=42,
        sha="a" * 40,
        check_id=9,
        check_name="docs/readthedocs.org:widget",
        details_url=url,
        category="unknown",
        verdict="flaky",
        verdict_by="maria",
    )
    await h.store.add_ci_observation(obs)
    prompts: list[str] = []

    def learn(task: Any) -> dict[str, Any]:
        prompts.append(task.prompt)
        return {
            "id": "rtd-unreadable-tree",
            "pattern": r"fatal: unable to read tree",
            "category": "infra",
            "description": "Read the Docs fetched a stale pull ref.",
        }

    h.runner.on("ci_diagnose", learn)
    await h.emit(
        Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo=REPO,
            payload={"command": COMMAND, "observation": obs.id, "by": "maria"},
        )
    )
    await h.settle()
    assert prompts and "unable to read tree" in prompts[0]
    [suggested] = await h.store.get_state(SUGGESTIONS.format(repo=REPO))
    assert suggested["id"] == "rtd-unreadable-tree"


def test_an_agents_draft_keeps_only_valid_kinds_of_conflict() -> None:
    from auto_maintainer.playbooks.ci_rules import (
        CiRulesDraft,
        ResolveKindDraft,
        checked,
    )

    draft = CiRulesDraft(
        resolve_kinds=[
            ResolveKindDraft(name="install_targets", paths=["requirements/install.sh"]),
            ResolveKindDraft(name="Bad Name!", paths=["x"]),
            ResolveKindDraft(name="nopaths", paths=[]),
            ResolveKindDraft(name="install_targets", paths=["setup.py"]),
        ]
    )
    kept, dropped = checked(draft, "", [])
    assert [k.name for k in kept.resolve_kinds] == ["install_targets"]
    assert len(dropped) == 3


async def test_a_resolution_waits_for_a_scheduler_without_a_sign_in(
    harness: Harness,
) -> None:
    h = harness
    _conflicting(h)
    h.runner.on("fix", _resolving("intro\nours line\ntheirs line\n"))
    await _schedule(h, 42, by="bob")  # bob has no dashboard sign-in to push with
    await h.settle()
    [fix] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    assert fix.status == ActionStatus.PROPOSED and fix.action.draft_for == "bob"
    state = await _phase(h, 42)
    assert state.phase == "resolving" and "waits for bob to approve" in state.detail


async def test_a_base_merge_waits_for_its_scheduler_to_sign_in(
    harness: Harness,
) -> None:
    """A base merge is a commit on the contributor's branch: the schedule makes it
    only as the maintainer who scheduled the PR, never as the service, whose account
    may be a GitHub App that cannot write to a fork."""
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success"), behind_base=True))
    await _schedule(h, 42, by="bob")  # bob has no dashboard sign-in to act with
    await h.settle()
    assert not h.forge.writes_of("update_branch"), "never as the service"
    state = await _phase(h, 42)
    assert state.phase == "blocked" and state.blocked_on == "scheduler_sign_in"
    assert "bob, who has not signed in to the dashboard" in state.detail
    # Its next look after bob signs in takes the base merge, as bob.
    await h.service.a.user_tokens.set("bob", UserToken(token="b"))
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    [update] = h.forge.writes_of("update_branch")
    assert update["number"] == 42 and update["author"] == "bob"


async def test_an_automatic_schedule_merges_the_base_in_as_the_one_who_turned_it_on(
    harness: Harness,
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success"), behind_base=True))
    await _schedule(h, 42, auto=True)
    await h.settle()
    [update] = h.forge.writes_of("update_branch")
    assert update["author"] == "maria", "a base merge brings in only the base"


async def test_an_automatic_schedule_never_pushes_a_resolution_by_itself(
    harness: Harness,
) -> None:
    h = harness
    _conflicting(h)
    h.runner.on("fix", _resolving("intro\nours line\ntheirs line\n"))
    await _schedule(h, 42, auto=True)
    await h.settle()
    [fix] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    assert fix.status == ActionStatus.PROPOSED, "maria never saw this PR"


def _rtd(conclusion: str | None) -> CheckRun:
    """Read the Docs' build of the PR: a commit status, with no run to rerun."""
    return CheckRun(
        id=9001,
        name="docs/readthedocs.org:widget",
        status=CheckStatus.COMPLETED if conclusion else CheckStatus.IN_PROGRESS,
        conclusion=CheckConclusion(conclusion) if conclusion else None,
        details_url="https://app.readthedocs.org/projects/widget/builds/9/",
    )


def _flaky(h: Harness) -> None:
    """The first look calls the unit job a flake, and the docs build the runner's."""

    def look(task: Any) -> dict[str, Any]:
        one = {"confidence": 0.9, "explanation": "not the change"}
        if "readthedocs" in task.prompt and "unit" in task.prompt:
            return {
                "jobs": [
                    {**one, "job": "unit", "category": "flaky"},
                    {**one, "job": "docs/readthedocs.org:widget", "category": "infra"},
                ]
            }
        return {**one, "category": "flaky"}

    h.runner.on("ci_diagnose", look)


async def test_a_finished_runs_flake_is_rerun_while_read_the_docs_still_builds(
    harness: Harness,
) -> None:
    h = harness
    _flaky(h)
    h.forge.job_logs[420] = "NCCL timeout on the runner\n"
    h.forge.put_pr(_ready(42, "a" * 40, [*_ci(42, "failure"), _rtd(None)]))
    await _schedule(h, 42)
    await h.settle()
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 4200}]
    state = await _phase(h, 42)
    assert state.phase == "rerunning" and "while the rest of CI runs" in state.detail


async def test_a_failed_docs_build_does_not_hold_back_the_others_reruns(
    harness: Harness,
) -> None:
    h = harness
    # As on RLinf, the branch rules require the docs build.
    info = h.forge.repos[REPO]
    h.forge.add_repo(
        info.model_copy(update={"required_checks": ["docs/readthedocs.org:widget"]})
    )
    _flaky(h)
    h.runner.on("ci_root_cause", lambda t: {"causes": []})
    h.forge.job_logs[420] = "NCCL timeout on the runner\n"
    pr = _ready(42, "a" * 40, [*_ci(42, "failure"), _rtd("failure")])
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 4200}]
    state = await _phase(h, 42)
    assert state.phase == "rerunning"
    assert (
        "readthedocs" in state.detail and "judged once the reruns end" in state.detail
    )
    # The rerun passes; the docs build still fails: now it goes to the failure lane.
    h.clock.advance(minutes=20)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(421, "unit", "success", 4200, workflow="CI", attempt=2),
                    _rtd("failure"),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    failed = await _phase(h, 42)
    assert failed.phase == "failed" and "readthedocs" in failed.detail
    assert len(h.forge.writes_of("rerun_failed_jobs")) == 1


async def test_a_real_failure_of_a_finished_run_fails_the_pr_while_others_run(
    harness: Harness,
) -> None:
    h = harness
    h.runner.on(
        "ci_diagnose",
        lambda t: {
            "category": "pr_caused",
            "confidence": 0.9,
            "explanation": "it breaks",
        },
    )
    h.runner.on(
        "ci_root_cause",
        lambda t: {
            "causes": [
                {
                    "jobs": ["unit"],
                    "failing": "tests/test_m.py::test_x",
                    "origin": "change",
                    "cause": "The new branch returns None.",
                    "confidence": 0.8,
                }
            ]
        },
    )
    h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
    h.forge.put_pr(_ready(42, "a" * 40, [*_ci(42, "failure"), _rtd(None)]))
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "failed"
    # Read the Docs still building does not bring it back out of the failure lane.
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert (await _phase(h, 42)).phase == "failed"
    assert not h.forge.writes_of("rerun_failed_jobs")


async def test_a_base_merge_refused_for_the_schedulers_scope_waits_for_a_new_sign_in(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success"), behind_base=True))
    update = h.forge.update_branch
    h.forge.fail_next["update_branch"] = RuntimeError(
        "GitHubError: GitHub API error 403: the base branch's new commits change "
        "workflow files, and maria's dashboard sign-in may not change workflow files "
        "(it lacks the workflow scope)"
    )
    await _schedule(h, 42)
    await h.settle()
    state = await _phase(h, 42)
    assert state.phase == "blocked" and state.blocked_on == "person_scope"
    assert "maria's dashboard sign-in lacks the workflow scope" in state.detail
    assert not h.service.scope_request(), "the service's own sign-in is not the one"
    # A change to the PR does not mend a sign-in: no attempt, it stays blocked.
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert (await _phase(h, 42)).phase == "blocked"
    assert not h.forge.writes_of("update_branch")
    # maria signs in again and retries: a new attempt goes, as an action of its own.
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        out = await maria.post(f"/api/merge-schedule/{REPO}/42/retry")
        assert out.status_code == 200, out.text
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("update_branch")] == [42]
    # Behind again, unscheduled, and scheduled anew at the same head: its attempts
    # count afresh, yet none is taken for one of the earlier schedule's.
    pr = await h.forge.get_pr(REPO, 42)
    h.forge.put_pr(pr.model_copy(update={"behind_base": True}))
    async with _as(app, "maria") as maria:
        assert (await maria.delete(f"/api/merge-schedule/{REPO}/42")).status_code == 200
        await h.settle()
        h.clock.advance(minutes=1)
        again = await maria.post(
            f"/api/merge-schedule/{REPO}/schedule", json={"number": 42}
        )
        assert again.status_code == 200, again.text
    await h.settle()
    assert len(h.forge.writes_of("update_branch")) == 2, "scheduled anew, it tried anew"
    del update


async def test_waking_a_blocked_base_merge_sends_a_new_update_each_time(
    harness: Harness,
) -> None:
    # RLinf#1844: the woken update reused the refused one's key, so the pipeline
    # dropped it as a duplicate and the PR sat in "merging main in".
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success"), behind_base=True))
    refusal = (
        "GitHub API error 403: refusing to allow an OAuth App to create or update "
        "workflow `.github/workflows/ci-tests.yml` without `workflow` scope"
    )
    h.forge.fail_next["update_branch"] = RuntimeError(refusal)
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "blocked"

    async def wake() -> None:
        # A new sign-in wakes what a missing scope held back.
        h.clock.advance(minutes=5)
        h.service.info.started_at = h.clock.now()
        await h.service._wake_blocked(REPO)
        await h.settle()

    # Woken, it tries again, and GitHub refuses that attempt too.
    h.forge.fail_next["update_branch"] = RuntimeError(refusal)
    await wake()
    assert (await _phase(h, 42)).phase == "blocked"
    updates = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_UPDATE_BRANCH])
    assert len({u.action.idempotency_key for u in updates}) == 2
    # Woken again, the third attempt goes through.
    await wake()
    assert [w["number"] for w in h.forge.writes_of("update_branch")] == [42]
    assert (await _phase(h, 42)).phase != "blocked"


async def test_a_standby_host_records_the_schedules_steps_without_taking_them(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={"merge": {"enabled": True}, "ci": {"required_workflows": ["CI"]}},
        standby=True,
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.forge.put_pr(_ready(42, "a" * 40, _ci(42, "success")))
        await _schedule(h, 42)
        await h.settle()
        assert not h.forge.writes_of("merge"), "the serving host merges it"
        [merge] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_MERGE])
        assert merge.status == ActionStatus.SHADOWED
    finally:
        await h.close()


async def test_ci_waits_while_github_works_out_whether_the_pr_conflicts(
    harness: Harness,
) -> None:
    from auto_maintainer.domain.snapshot import Mergeable

    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, [], labels=[], mergeable=Mergeable.UNKNOWN))
    await _schedule(h, 42)
    await h.settle()
    state = await _phase(h, 42)
    assert "whether it merges cleanly" in state.detail
    assert not h.forge.writes_of("add_labels"), "no CI started on a guess"
    # GitHub reports the conflict a moment later: the schedule resolves it instead.
    _conflicting(h)
    h.runner.on("fix", _resolving("intro\nours line\ntheirs line\n"))
    h.clock.advance(minutes=2)
    await h.emit(Event(kind=EventKind.MERGE_QUEUE, repo=REPO, number=42))
    await h.settle()
    assert (await _phase(h, 42)).phase == "resolving"
    assert not h.forge.writes_of("add_labels")


async def test_not_ready_view_reports_all_blockers_checks_hygiene_details_and_drafts(
    harness: Harness, tmp_path: Path
) -> None:
    """The merge schedule view lists every open unarmed PR (including drafts),
    reports all failing reasons without truncating to 3, includes full structured
    check status with hygiene failure details, and sorts fewest blockers first."""
    from auto_maintainer.domain.snapshot import Mergeable, Review, ReviewThread
    from auto_maintainer.playbooks.hygiene import hygiene_key

    h = harness
    # PR #50: only 1 blocker (missing approval).
    pr_almost = make_pr(number=50, sha="1" * 40, reviews=[])
    # PR #51: 4+ blockers (no approvals, changes requested, unresolved thread,
    # conflict, and failed hygiene check with message).
    pr_many = make_pr(
        number=51,
        sha="2" * 40,
        reviews=[Review(id=1, author="bob", state=ReviewEventState.CHANGES_REQUESTED)],
        threads=[ReviewThread(id="t1", is_resolved=False, path="a.py", line=1)],
        mergeable=Mergeable.CONFLICTING,
    )
    # PR #52: draft PR — still visible in not_ready (never in candidates).
    pr_draft = _ready(52, "3" * 40, []).model_copy(update={"is_draft": True})
    for pr in (pr_almost, pr_many, pr_draft):
        h.forge.put_pr(pr)
    await h.poll()
    await h.store.set_state(
        hygiene_key(REPO, 51),
        {
            "sha": "2" * 40,
            "results": [
                {
                    "id": "title",
                    "blocking": True,
                    "passed": False,
                    "skipped": False,
                    "message": "must follow Conventional Commits",
                }
            ],
        },
    )
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "bob") as bob:
        view = (await bob.get(f"/api/merge-schedule/{REPO}/view")).json()
    assert not any(c["number"] == 52 for c in view["candidates"])
    by_num = {r["number"]: r for r in view["not_ready"]}
    assert set(by_num) >= {50, 51, 52}
    # Sorted: non-drafts with fewest blockers first, drafts last.
    order = [r["number"] for r in view["not_ready"] if r["number"] in (50, 51, 52)]
    assert order == [50, 51, 52]
    # All blockers reported (not truncated to 3) + hygiene detail preserved.
    assert len(by_num[51]["reasons"]) >= 4
    checks_51 = {c["name"]: c for c in by_num[51]["checks"]}
    assert checks_51["approvals"]["ok"] is False
    assert checks_51["no_changes_requested"]["ok"] is False
    assert checks_51["threads_resolved"]["ok"] is False
    assert checks_51["no_conflict"]["ok"] is False
    assert checks_51["hygiene:title"]["ok"] is False
    assert "Conventional Commits" in checks_51["hygiene:title"]["detail"]
    # Draft PR clearly flagged.
    assert by_num[52]["draft"] is True
    assert any(
        c["condition"] == "not_draft" and not c["ok"] for c in by_num[52]["checks"]
    )


async def test_early_flaky_failure_in_running_workflow_waits_then_reruns(
    harness: Harness,
) -> None:
    """When a job fails with a flake while long-tail jobs in the SAME workflow run
    are still running, diagnose immediately, do NOT cancel the running workflow,
    do not re-diagnose the same failed check on intermediate polls, and call
    rerun-failed-jobs once the workflow run completes — up to max_per_sha."""
    h = harness
    diagnose_calls = 0

    def _on_diagnose(task: Any) -> dict[str, Any]:
        nonlocal diagnose_calls
        diagnose_calls += 1
        return {
            "category": "flaky",
            "confidence": 0.9,
            "explanation": "NCCL timeout",
        }

    h.runner.on("ci_diagnose", _on_diagnose)
    h.runner.on("ci_root_cause", lambda t: {"causes": []})
    # Log with no error keyword so fingerprint is None: proves skipping re-diagnosis
    # does not rely on observation fingerprint caching.
    h.forge.job_logs[420] = "NCCL timeout on the runner\n"
    pr = _ready(
        42,
        "a" * 40,
        [
            _job(420, "unit", "failure", 4200, workflow="CI", attempt=1),
            _job(421, "e2e-long", None, 4200, workflow="CI", attempt=1),
        ],
    )
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()

    # Diagnosed immediately while e2e-long is still in flight; workflow is NOT
    # cancelled and NOT rerun yet so healthy running/queued jobs can finish.
    assert diagnose_calls == 1
    assert h.forge.writes_of("cancel_run") == []
    assert h.forge.writes_of("rerun_failed_jobs") == []
    state = await _phase(h, 42)
    assert state.phase == "running"
    assert state.cancel_to_rerun == []
    assert state.wait_to_rerun == [4200]
    assert state.wait_to_rerun_checks == [420]
    assert "waiting for running CI to finish before rerunning unit" in state.detail

    # Intermediate polls while e2e-long is still running do not cancel, rerun,
    # or re-diagnose check 420.
    h.clock.advance(minutes=2)
    await h.emit(Event(kind=EventKind.CHECKS_UPDATED, repo=REPO, number=42))
    await h.settle()
    h.clock.advance(minutes=2)
    await h.service.engine.tick()
    await h.settle()
    assert diagnose_calls == 1
    assert h.forge.writes_of("cancel_run") == []
    assert h.forge.writes_of("rerun_failed_jobs") == []
    state = await _phase(h, 42)
    assert state.phase == "running"
    assert state.wait_to_rerun == [4200]
    assert state.wait_to_rerun_checks == [420]
    assert "waiting for running CI to finish before rerunning unit" in state.detail

    # Once e2e-long finishes (passing), rerun-failed-jobs fires immediately
    # without re-diagnosing check 420, preserving the passing e2e-long job.
    h.clock.advance(minutes=10)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(420, "unit", "failure", 4200, workflow="CI", attempt=1),
                    _job(421, "e2e-long", "success", 4200, workflow="CI", attempt=1),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert diagnose_calls == 1
    assert h.forge.writes_of("cancel_run") == []
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 4200}]
    state = await _phase(h, 42)
    assert state.phase == "rerunning"
    assert state.wait_to_rerun == []
    assert state.wait_to_rerun_checks == []

    # Attempt 2 flakes again mid-run while another rerun job is still running:
    # still no cancel; waits for attempt 2 to complete, then reruns again.
    h.clock.advance(minutes=5)
    h.forge.job_logs[422] = "NCCL timeout on the runner\n"
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(421, "e2e-long", "success", 4200, workflow="CI", attempt=1),
                    _job(422, "unit", "failure", 4200, workflow="CI", attempt=2),
                    _job(423, "unit-2", None, 4200, workflow="CI", attempt=2),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert diagnose_calls == 2
    assert h.forge.writes_of("cancel_run") == []
    assert len(h.forge.writes_of("rerun_failed_jobs")) == 1
    state = await _phase(h, 42)
    assert state.phase == "running"
    assert state.wait_to_rerun == [4200]
    assert state.wait_to_rerun_checks == [422]

    h.clock.advance(minutes=5)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(421, "e2e-long", "success", 4200, workflow="CI", attempt=1),
                    _job(422, "unit", "failure", 4200, workflow="CI", attempt=2),
                    _job(423, "unit-2", "success", 4200, workflow="CI", attempt=2),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert diagnose_calls == 2
    assert h.forge.writes_of("cancel_run") == []
    assert len(h.forge.writes_of("rerun_failed_jobs")) == 2
    state = await _phase(h, 42)
    assert state.phase == "rerunning"
    assert state.wait_to_rerun == []
    assert state.wait_to_rerun_checks == []

    # Attempt 3 flakes past max_per_sha (2): moves to failure lane without cancelling.
    h.clock.advance(minutes=5)
    h.forge.job_logs[424] = "NCCL timeout on the runner\n"
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(421, "e2e-long", "success", 4200, workflow="CI", attempt=1),
                    _job(424, "unit", "failure", 4200, workflow="CI", attempt=3),
                    _job(425, "unit-2", None, 4200, workflow="CI", attempt=3),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert h.forge.writes_of("cancel_run") == []
    assert len(h.forge.writes_of("rerun_failed_jobs")) == 2
    assert (await _phase(h, 42)).phase == "failed"


async def test_mid_run_flaky_then_second_flaky_and_real_failure_in_same_workflow(
    harness: Harness,
) -> None:
    """While waiting for a workflow with a mid-run flaky failure to finish:
    - a second flaky/infra job in the same run is diagnosed once (without
      re-diagnosing the first) and both wait for completion;
    - a real mid-run failure in the same run still surfaces immediately to the
      failure lane without cancelling or rerunning."""
    h = harness
    diagnosed_prompts: list[str] = []

    def _on_diagnose(task: Any) -> dict[str, Any]:
        diagnosed_prompts.append(task.prompt)
        if "unit-flaky" in task.prompt:
            return {
                "category": "flaky",
                "confidence": 0.9,
                "explanation": "NCCL timeout",
            }
        if "gpu-infra" in task.prompt:
            return {
                "category": "infra",
                "confidence": 0.9,
                "explanation": "runner lost connection",
            }
        return {
            "category": "pr_caused",
            "confidence": 0.9,
            "explanation": "assertion breaks",
        }

    h.runner.on("ci_diagnose", _on_diagnose)
    h.runner.on(
        "ci_root_cause",
        lambda t: {
            "causes": [
                {
                    "jobs": ["real-bug"],
                    "failing": "tests/test_m.py::test_x",
                    "origin": "change",
                    "cause": "Return value changed from int to None.",
                    "confidence": 0.9,
                }
            ]
        },
    )
    h.forge.job_logs[420] = "NCCL timeout\n"
    h.forge.job_logs[421] = "runner lost connection\n"
    h.forge.job_logs[422] = "FAILED tests/test_m.py::test_x\n"
    pr = _ready(
        42,
        "a" * 40,
        [
            _job(420, "unit-flaky", "failure", 4200, workflow="CI", attempt=1),
            _job(421, "gpu-infra", None, 4200, workflow="CI", attempt=1),
            _job(422, "real-bug", None, 4200, workflow="CI", attempt=1),
            _job(423, "e2e-long", None, 4200, workflow="CI", attempt=1),
        ],
    )
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()
    assert len(diagnosed_prompts) == 1
    assert "unit-flaky" in diagnosed_prompts[0]
    state = await _phase(h, 42)
    assert state.phase == "running"
    assert state.wait_to_rerun == [4200]
    assert state.wait_to_rerun_checks == [420]

    # Second job fails with an infra error: only gpu-infra is diagnosed;
    # unit-flaky is not re-diagnosed; still no cancel or rerun.
    h.clock.advance(minutes=2)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(420, "unit-flaky", "failure", 4200, workflow="CI", attempt=1),
                    _job(421, "gpu-infra", "failure", 4200, workflow="CI", attempt=1),
                    _job(422, "real-bug", None, 4200, workflow="CI", attempt=1),
                    _job(423, "e2e-long", None, 4200, workflow="CI", attempt=1),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_UPDATED, repo=REPO, number=42))
    await h.settle()
    assert len(diagnosed_prompts) == 2
    assert "gpu-infra" in diagnosed_prompts[1]
    assert "unit-flaky" not in diagnosed_prompts[1]
    assert h.forge.writes_of("cancel_run") == []
    assert h.forge.writes_of("rerun_failed_jobs") == []
    state = await _phase(h, 42)
    assert state.phase == "running"
    assert state.wait_to_rerun == [4200]
    assert state.wait_to_rerun_checks == [420, 421]

    # Third job fails with a real bug while e2e-long still runs: surfaces to the
    # failure lane immediately without re-diagnosing unit-flaky or gpu-infra.
    h.clock.advance(minutes=2)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(420, "unit-flaky", "failure", 4200, workflow="CI", attempt=1),
                    _job(421, "gpu-infra", "failure", 4200, workflow="CI", attempt=1),
                    _job(422, "real-bug", "failure", 4200, workflow="CI", attempt=1),
                    _job(423, "e2e-long", None, 4200, workflow="CI", attempt=1),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_UPDATED, repo=REPO, number=42))
    await h.settle()
    assert len(diagnosed_prompts) == 3
    assert "real-bug" in diagnosed_prompts[2]
    assert "unit-flaky" not in diagnosed_prompts[2]
    assert "gpu-infra" not in diagnosed_prompts[2]
    assert h.forge.writes_of("cancel_run") == []
    assert h.forge.writes_of("rerun_failed_jobs") == []
    state = await _phase(h, 42)
    assert state.phase == "failed"
    assert state.failed_jobs == ["real-bug"]
    assert state.wait_to_rerun == []
    assert state.wait_to_rerun_checks == []


async def test_real_failure_arriving_on_workflow_completion_blocks_deferred_rerun(
    harness: Harness,
) -> None:
    """When a workflow with a deferred mid-run flake completes with an additional
    undiagnosed real failure, diagnose the new failure before rerunning and send
    the PR to the failure lane instead of issuing a wasted rerun."""
    h = harness
    diagnosed_prompts: list[str] = []

    def _on_diagnose(task: Any) -> dict[str, Any]:
        diagnosed_prompts.append(task.prompt)
        if "unit-flaky" in task.prompt:
            return {
                "category": "flaky",
                "confidence": 0.9,
                "explanation": "NCCL timeout",
            }
        return {
            "category": "pr_caused",
            "confidence": 0.9,
            "explanation": "assertion breaks",
        }

    h.runner.on("ci_diagnose", _on_diagnose)
    h.runner.on(
        "ci_root_cause",
        lambda t: {
            "causes": [
                {
                    "jobs": ["e2e-real"],
                    "failing": "tests/test_e2e.py::test_y",
                    "origin": "change",
                    "cause": "Regression in e2e.",
                    "confidence": 0.9,
                }
            ]
        },
    )
    h.forge.job_logs[420] = "NCCL timeout\n"
    h.forge.job_logs[421] = "FAILED tests/test_e2e.py::test_y\n"
    pr = _ready(
        42,
        "a" * 40,
        [
            _job(420, "unit-flaky", "failure", 4200, workflow="CI", attempt=1),
            _job(421, "e2e-real", None, 4200, workflow="CI", attempt=1),
        ],
    )
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).wait_to_rerun == [4200]
    assert len(diagnosed_prompts) == 1

    # Workflow finishes because e2e-real failed (real bug).
    h.clock.advance(minutes=10)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(420, "unit-flaky", "failure", 4200, workflow="CI", attempt=1),
                    _job(421, "e2e-real", "failure", 4200, workflow="CI", attempt=1),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert len(diagnosed_prompts) == 2
    assert "e2e-real" in diagnosed_prompts[1]
    assert "unit-flaky" not in diagnosed_prompts[1]
    assert h.forge.writes_of("cancel_run") == []
    assert h.forge.writes_of("rerun_failed_jobs") == []
    state = await _phase(h, 42)
    assert state.phase == "failed"
    assert state.failed_jobs == ["e2e-real"]
    assert state.wait_to_rerun == []
    assert state.wait_to_rerun_checks == []


async def test_finished_workflow_reruns_immediately_while_running_workflow_waits(
    harness: Harness,
) -> None:
    """When one workflow finished with a flake and another workflow has an
    in-progress infra failure, rerun the finished workflow at once and let the
    still-running workflow finish before rerunning it."""
    h = harness
    h.runner.on(
        "ci_diagnose",
        lambda t: {
            "jobs": [
                {
                    "job": "lint",
                    "category": "flaky",
                    "confidence": 0.9,
                    "explanation": "transient registry blip",
                },
                {
                    "job": "unit",
                    "category": "infra",
                    "confidence": 0.9,
                    "explanation": "runner disconnected",
                },
            ]
        },
    )
    h.forge.job_logs[430] = "transient registry blip\n"
    h.forge.job_logs[420] = "runner disconnected\n"
    pr = _ready(
        42,
        "a" * 40,
        [
            _job(430, "lint", "failure", 4300, workflow="Lint", attempt=1),
            _job(420, "unit", "failure", 4200, workflow="CI", attempt=1),
            _job(421, "e2e-long", None, 4200, workflow="CI", attempt=1),
        ],
    )
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()

    # Finished workflow 4300 reruns immediately; still-running workflow 4200 is
    # NOT cancelled and waits to finish.
    assert h.forge.writes_of("cancel_run") == []
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 4300}]
    state = await _phase(h, 42)
    assert state.phase == "rerunning"
    assert state.wait_to_rerun == [4200]
    assert state.wait_to_rerun_checks == [420]

    # Once workflow 4200 completes (even while Lint attempt 2 is still running),
    # workflow 4200 reruns immediately.
    h.clock.advance(minutes=5)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(431, "lint", None, 4300, workflow="Lint", attempt=2),
                    _job(420, "unit", "failure", 4200, workflow="CI", attempt=1),
                    _job(421, "e2e-long", "success", 4200, workflow="CI", attempt=1),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert h.forge.writes_of("cancel_run") == []
    assert h.forge.writes_of("rerun_failed_jobs") == [
        {"repo": REPO, "run_id": 4300},
        {"repo": REPO, "run_id": 4200},
    ]
    state = await _phase(h, 42)
    assert state.phase == "rerunning"
    assert state.wait_to_rerun == []
    assert state.wait_to_rerun_checks == []


async def test_early_real_failure_in_running_workflow_surfaces_and_reminds_scheduler(
    harness: Harness, tmp_path: Path
) -> None:
    """When a job fails with a real (non-flaky) failure while other jobs in the
    same workflow are still running, surface it immediately in the failure lane,
    notify @scheduler, expose it via /api/merge-schedule/my-failures, and allow
    retrying even while the long-tail job is still running."""
    h = harness
    h.runner.on(
        "ci_diagnose",
        lambda t: {
            "category": "pr_caused",
            "confidence": 0.9,
            "explanation": "assertion breaks",
        },
    )
    h.runner.on(
        "ci_root_cause",
        lambda t: {
            "causes": [
                {
                    "jobs": ["unit"],
                    "failing": "tests/test_m.py::test_x",
                    "origin": "change",
                    "cause": "Return value changed from int to None.",
                    "confidence": 0.9,
                }
            ]
        },
    )
    h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\nAssertionError\n"
    pr = _ready(
        42,
        "a" * 40,
        [
            _job(420, "unit", "failure", 4200, workflow="CI", attempt=1),
            _job(421, "e2e-long", None, 4200, workflow="CI", attempt=1),
        ],
    )
    h.forge.put_pr(pr)
    await h.poll()
    await _schedule(h, 42)
    await h.settle()

    # Moves to failure lane immediately while e2e-long is still running.
    state = await _phase(h, 42)
    assert state.phase == "failed"
    assert state.failed_jobs == ["unit"]
    assert state.causes and "Return value changed" in state.causes[0]
    assert h.forge.writes_of("rerun_failed_jobs") == []

    # Notifies the scheduler (@maria) with the failure and root cause.
    notifies = [
        r
        for r in await h.store.list_actions(
            repo=REPO, number=42, kinds=[ActionKind.NOTIFY]
        )
        if r.action.payload.get("event") == "merge.failed"
    ]
    assert len(notifies) == 1
    msg = notifies[0].action.payload["text"]
    assert "@maria" in msg and "Return value changed" in msg

    # Dashboard endpoints surface the failure to maria (scheduler), not bob.
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert view["me"] == "maria"
        assert [f["number"] for f in view["failed"]] == [42]
        assert view["failed"][0]["scheduled_by"] == "maria"

        mine = (await maria.get("/api/merge-schedule/my-failures")).json()
        assert [f["number"] for f in mine["failures"]] == [42]
        assert mine["failures"][0]["failed_jobs"] == ["unit"]
        assert mine["failures"][0]["scheduled_by"] == "maria"
    async with _as(app, "bob") as bob:
        other = (await bob.get("/api/merge-schedule/my-failures")).json()
        assert other["failures"] == []

    # Pressing Retry while e2e-long is still running cancels 4200 then reruns it.
    async with _as(app, "maria") as maria:
        out = await maria.post(f"/api/merge-schedule/{REPO}/42/retry")
        assert out.status_code == 200, out.text
    await h.settle()
    assert h.forge.writes_of("cancel_run") == [{"repo": REPO, "run_id": 4200}]
    assert (await _phase(h, 42)).cancel_to_rerun == [4200]

    h.clock.advance(seconds=30)
    h.forge.put_pr(
        pr.model_copy(
            update={
                "checks": [
                    _job(420, "unit", "failure", 4200, workflow="CI", attempt=1),
                    _job(421, "e2e-long", "cancelled", 4200, workflow="CI", attempt=1),
                ]
            }
        )
    )
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 4200}]
    assert (await _phase(h, 42)).cancel_to_rerun == []


def test_summary_job_in_gate_jobs_does_not_misclassify_cancelled_or_summary_failure() -> (
    None
):
    overlap = CiStart(
        gate_jobs=["check-changes", "ci-test-finish"],
        summary_jobs=["ci-test-finish"],
    )
    # Cancelled run whose always() summary job ended as failure is failed, not stopped.
    cancelled_pr = make_pr(
        labels=["run-ci"],
        checks=[
            _job(1, "check-changes", "success", 200),
            _job(2, "unit-tests", "cancelled", 200),
            _job(3, "ci-test-finish", "failure", 200),
        ],
    )
    view = ci_view(cancelled_pr, "run-ci", overlap)
    assert view.state == "failed"
    assert view.failed == []
    assert [c.name for c in view.cancelled] == ["unit-tests"]
    assert stopped_runs(cancelled_pr.checks, overlap) == set()
    plan = plan_run_ci(cancelled_pr, "run-ci", overlap)
    assert plan.state == "failed" and [r.run_id for r in plan.reruns] == [200]

    # Summary-only failure (no cancelled jobs, gate passed) is failed, not stopped.
    summary_only = make_pr(
        labels=["run-ci"],
        checks=[
            _job(4, "check-changes", "success", 201),
            _job(5, "unit-tests", "success", 201),
            _job(6, "ci-test-finish", "failure", 201),
        ],
    )
    view = ci_view(summary_only, "run-ci", overlap)
    assert view.state == "failed"
    assert [c.name for c in view.failed] == ["ci-test-finish"]
    plan = plan_run_ci(summary_only, "run-ci", overlap)
    assert plan.state == "failed" and [r.run_id for r in plan.reruns] == [201]

    # Genuine gate-stopped run still classifies as stopped and is never rerun.
    gate_stopped = make_pr(
        labels=["run-ci"],
        checks=[
            _job(7, "check-changes", "failure", 100),
            _job(8, "unit-tests", "skipped", 100),
            _job(9, "ci-test-finish", "failure", 100),
        ],
    )
    assert ci_view(gate_stopped, "run-ci", overlap).state == "stopped"
    assert stopped_runs(gate_stopped.checks, overlap) == {100}
    assert plan_run_ci(gate_stopped, "run-ci", overlap).state == "none"

    # A cancelled workflow beside a gate-stopped workflow is failed and only the
    # cancelled workflow is rerun.
    mixed = make_pr(
        labels=["run-ci"],
        checks=[
            _job(10, "check-changes", "failure", 100, workflow="CI Test"),
            _job(11, "ci-test-finish", "failure", 100, workflow="CI Test"),
            _job(12, "lint", "cancelled", 200, workflow="Lint"),
        ],
    )
    view = ci_view(mixed, "run-ci", overlap)
    assert view.state == "failed" and view.failed == []
    assert [c.name for c in view.cancelled] == ["lint"]
    plan = plan_run_ci(mixed, "run-ci", overlap)
    assert plan.state == "failed" and [r.run_id for r in plan.reruns] == [200]

    # Even if a summary job is only in gate_jobs, a cancelled run is not stopped.
    misconfigured = CiStart(gate_jobs=["check-changes", "ci-test-finish"])
    assert ci_view(cancelled_pr, "run-ci", misconfigured).state == "failed"


async def test_stall_look_never_reruns_gate_stopped_run(harness: Harness) -> None:
    h = harness
    prompts: list[str] = []

    def stalled(task):  # type: ignore[no-untyped-def]
        prompts.append(task.prompt)
        return {
            "cause": "Run 100 failed at check-changes; rerunning it.",
            "step": "rerun",
            "run_id": 100,
        }

    h.runner.on("ci_diagnose", stalled)
    h.forge.put_pr(
        _ready(
            42,
            "a" * 40,
            [
                _job(1, "check-changes", "failure", 100, workflow="CI"),
                _job(2, "unit", "skipped", 100, workflow="CI"),
            ],
        )
    )
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "starting"

    h.clock.advance(minutes=25)
    await h.service.engine.tick()
    await h.settle()

    assert len(prompts) == 1 and "[gate-stopped]" in prompts[0]
    assert h.forge.writes_of("rerun_failed_jobs") == []
    notifies = [
        r
        for r in await h.store.list_actions(
            repo=REPO, number=42, kinds=[ActionKind.NOTIFY]
        )
        if r.action.payload.get("event") == "merge.stalled"
    ]
    assert len(notifies) == 1


async def test_stall_look_never_reruns_superseded_run_but_reruns_eligible_latest(
    harness: Harness,
) -> None:
    h = harness
    prompts: list[str] = []
    # Case 1: run 100 is already superseded by in-progress run 200.
    h.runner.on(
        "ci_diagnose",
        lambda task: (
            prompts.append(task.prompt)
            or {
                "cause": "Earlier run 100 failed.",
                "step": "rerun",
                "run_id": 100,
            }
        ),
    )
    h.forge.put_pr(
        _ready(
            42,
            "a" * 40,
            [
                _job(1, "check-changes", "failure", 100, workflow="CI"),
                _job(2, "check-changes", "success", 200, workflow="CI"),
                _job(3, "unit", None, 200, workflow="CI"),
            ],
        )
    )
    await _schedule(h, 42)
    await h.settle()
    assert (await _phase(h, 42)).phase == "running"

    h.clock.advance(minutes=185)
    await h.service.engine.tick()
    await h.settle()

    assert len(prompts) == 1 and "[superseded]" in prompts[0]
    assert h.forge.writes_of("rerun_failed_jobs") == []
    notifies = [
        r
        for r in await h.store.list_actions(
            repo=REPO, number=42, kinds=[ActionKind.NOTIFY]
        )
        if r.action.payload.get("event") == "merge.stalled"
    ]
    assert len(notifies) == 1

    async def disarm(number: int) -> None:
        await h.store.delete_arm(REPO, number)
        await h.service.bus.publish(
            Event(kind=EventKind.MERGE_DISARMED, repo=REPO, number=number)
        )
        await h.settle()

    await disarm(42)

    # Case 2: a newer run of the same workflow appears while the stall check runs.
    called_case2 = False
    h.forge.put_pr(
        _ready(
            43,
            "b" * 40,
            [
                _job(10, "unit", None, 300, workflow="CI"),
                _job(11, "lint", "cancelled", 301, workflow="Lint"),
            ],
        )
    )

    def supersedes_during_ask(task):  # type: ignore[no-untyped-def]
        nonlocal called_case2
        called_case2 = True
        pr43 = h.forge.prs[(REPO, 43)]
        h.forge.put_pr(
            pr43.model_copy(
                update={
                    "checks": [
                        *pr43.checks,
                        _job(12, "lint", None, 302, workflow="Lint"),
                    ]
                }
            )
        )
        return {
            "cause": "Lint run 301 was cancelled.",
            "step": "rerun",
            "run_id": 301,
        }

    h.runner.on("ci_diagnose", supersedes_during_ask)
    await _schedule(h, 43)
    await h.settle()
    assert (await _phase(h, 43)).phase == "running"
    h.clock.advance(minutes=185)
    await h.service.engine.tick()
    await h.settle()
    assert called_case2
    assert h.forge.writes_of("rerun_failed_jobs") == []

    await disarm(43)

    # Case 3: an eligible latest finished cancelled run IS rerun.
    h.forge.put_pr(
        _ready(
            44,
            "c" * 40,
            [
                _job(20, "unit", None, 400, workflow="CI"),
                _job(21, "lint", "cancelled", 401, workflow="Lint"),
            ],
        )
    )
    h.runner.on(
        "ci_diagnose",
        lambda task: {
            "cause": "Lint run 401 was cancelled.",
            "step": "rerun",
            "run_id": 401,
        },
    )
    await _schedule(h, 44)
    await h.settle()
    assert (await _phase(h, 44)).phase == "running"
    h.clock.advance(minutes=185)
    await h.service.engine.tick()
    await h.settle()
    assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 401}]


async def test_cancelled_run_with_overlapping_summary_and_gate_job_reruns_in_schedule(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "extends": ["github-actions"],
            "merge": {"enabled": True},
            "ci": {
                "required_workflows": ["CI Test"],
                "start": {
                    "gate_jobs": ["check-changes", "ci-test-finish"],
                    "summary_jobs": ["ci-test-finish"],
                    "start_minutes": 5,
                },
            },
            "labels": {"roles": {"ci_gate": "run-ci"}},
        },
    )
    try:
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.put_pr(
            _ready(
                42,
                "a" * 40,
                [
                    _job(1, "check-changes", "failure", 100, workflow="CI Test"),
                    _job(2, "ci-test-finish", "failure", 100, workflow="CI Test"),
                    _job(3, "check-changes", "success", 200, workflow="CI Test"),
                    _job(4, "unit", "cancelled", 200, workflow="CI Test"),
                    _job(5, "ci-test-finish", "failure", 200, workflow="CI Test"),
                ],
            )
        )
        await _schedule(h, 42)
        await h.settle()
        assert h.forge.writes_of("rerun_failed_jobs") == [{"repo": REPO, "run_id": 200}]
        assert (await _phase(h, 42)).phase == "rerunning"
    finally:
        await h.close()


async def test_merge_succeeds_when_commit_history_mentions_priority_tier_or_mentions(
    harness: Harness,
) -> None:
    """PRs whose title mentions P0/P1 or @handles, or whose trailers have
    non-English contributor names, still squash-merge cleanly through the leak
    guard, without dumping individual commit subjects into the merge body."""
    h = harness
    pr = _ready(42, "a" * 40, _ci(42, "success")).model_copy(
        update={
            "title": "docs: fix P0 bugs, thanks @contributor",
            "commits": [
                Commit(
                    sha="a" * 40,
                    message=(
                        "docs: fix P0 bugs and 中文说明\n\n"
                        "Signed-off-by: 廖睿浩 <liao@example.com>"
                    ),
                    author_login="alice",
                    author_name="廖睿浩",
                    author_email="liao@example.com",
                ),
                Commit(
                    sha="b" * 40,
                    message="fix: follow-up",
                    author_login="bob",
                    author_name="李文博",
                    author_email="li@example.com",
                ),
            ],
        }
    )
    h.forge.put_pr(pr)
    await _schedule(h, 42)
    await h.settle()
    merges = h.forge.writes_of("merge")
    assert len(merges) == 1
    assert merges[0]["subject"] == "docs: fix P0 bugs, thanks @contributor (#42)"
    assert merges[0]["body"] == (
        "Signed-off-by: 廖睿浩 <liao@example.com>\nCo-authored-by: 李文博 <li@example.com>"
    )


async def test_missed_failed_merge_action_blocks_instead_of_looping_in_merging(
    harness: Harness,
) -> None:
    """If a PR_MERGE action failed while the merge job was busy (so action.failed
    was missed), the next wake must transition to blocked instead of re-submitting
    the same idempotency key and staying stuck in merging forever."""
    from auto_maintainer.domain.actions import MergePayload, Provenance, make_action
    from auto_maintainer.domain.records import ActionRecord

    h = harness
    h.service.info.started_at = h.clock.now()
    h.clock.advance(seconds=10)

    pr = _ready(42, "a" * 40, _ci(42, "success"))
    h.forge.put_pr(pr)
    # Pre-seed the exact PR_MERGE action as FAILED during this service start,
    # simulating an action that failed while the job was busy and missed action.failed.
    arm = MergeArm(
        repo=REPO,
        number=42,
        sha=pr.head_sha,
        armed_by="maria",
        armed_at=h.clock.now(),
        armer_permission=Permission.ADMIN,
        position=1.0,
    )
    await h.store.save_arm(arm)
    disc = f"schedule:{int(arm.armed_at.timestamp())}:merge"
    failed_action = make_action(
        ActionKind.PR_MERGE,
        REPO,
        MergePayload(
            method="squash",
            subject=f"{pr.title} (#42)",
            body="",
            armed_by=arm.armed_by,
        ),
        number=42,
        head_sha=pr.head_sha,
        discriminator=disc,
        provenance=Provenance(
            playbook="merge",
            requested_by=arm.armed_by,
            scheduled_by=arm.armed_by,
        ),
    )
    await h.store.add_action(
        ActionRecord(
            action=failed_action,
            status=ActionStatus.FAILED,
            error="GitHub refused: required status check missing",
            created_at=h.clock.now(),
            updated_at=h.clock.now(),
        )
    )
    await h.emit(
        Event(
            kind=EventKind.MERGE_ARMED,
            repo=REPO,
            number=42,
            sha=pr.head_sha,
            payload={"by": "maria", "armed_at": arm.armed_at.isoformat()},
        )
    )
    await h.settle()
    st = await _phase(h, 42)
    assert st.phase == "blocked"
    assert "required status check missing" in st.detail
    assert st.merge_attempts == 1
    assert not h.forge.writes_of("merge")


async def test_running_ci_poll_refreshes_snapshot_and_avoids_duplicate_detail(
    harness: Harness, tmp_path: Path
) -> None:
    """While CI is running, the merge job's periodic read refreshes the stored
    snapshot so the Merge page's ``ci`` counts stay current, leaves ``detail``
    empty instead of duplicating running/passed counts, does not double-wake
    itself on the resulting ``checks.completed`` event, and still publishes
    other diffs (such as a new comment) so later polls never swallow them."""
    from auto_maintainer.domain.snapshot import IssueComment
    from auto_maintainer.playbooks.merge import RUNNING_POLL_SECONDS

    h = harness
    initial_checks = [
        _job(1, "lint", "success", 4200, workflow="CI"),
        _job(2, "unit", None, 4200, workflow="CI"),
        _job(3, "e2e", None, 4200, workflow="CI"),
    ]
    pr = _ready(42, "a" * 40, initial_checks)
    h.forge.put_pr(pr)
    await h.poll()
    await _schedule(h, 42)
    await h.settle()

    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        [row] = view["scheduled"]
        assert row["phase"] == "running"
        assert row["detail"] == ""
        assert row["ci"] == {
            "state": "running",
            "passed": 1,
            "running": 2,
            "failed": [],
        }

        # Another job finishes and someone comments on the forge, without a repo poll.
        progressed_checks = [
            _job(1, "lint", "success", 4200, workflow="CI"),
            _job(2, "unit", "success", 4200, workflow="CI"),
            _job(3, "e2e", None, 4200, workflow="CI"),
        ]
        h.forge.put_pr(
            pr.model_copy(
                update={
                    "checks": progressed_checks,
                    "comments": [
                        IssueComment(id=99, author="alice", body="still waiting on e2e")
                    ],
                }
            )
        )

        seen_events: list[Event] = []

        async def record_event(event: Event) -> None:
            seen_events.append(event)

        h.service.bus.subscribe(record_event)

        orig_get_pr = h.forge.get_pr
        reads = 0

        async def counting_get_pr(repo: str, number: int):  # type: ignore[no-untyped-def]
            nonlocal reads
            if repo == REPO and number == 42:
                reads += 1
            return await orig_get_pr(repo, number)

        h.forge.get_pr = counting_get_pr  # type: ignore[method-assign]

        h.clock.advance(seconds=RUNNING_POLL_SECONDS)
        await h.service.engine.tick()
        await h.settle()

        assert reads == 1, "merge job must not double-wake on its own snapshot refresh"
        kinds = [e.kind for e in seen_events]
        assert EventKind.CHECKS_COMPLETED in kinds
        assert EventKind.PR_COMMENT in kinds

        stored = await h.store.get_snapshot(REPO, 42)
        assert stored is not None
        assert {c.name: c.status for c in stored.checks} == {
            "lint": CheckStatus.COMPLETED,
            "unit": CheckStatus.COMPLETED,
            "e2e": CheckStatus.IN_PROGRESS,
        }

        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        [row] = view["scheduled"]
        assert row["phase"] == "running"
        assert row["detail"] == ""
        assert row["ci"] == {
            "state": "running",
            "passed": 2,
            "running": 1,
            "failed": [],
        }


# -- resolve_all switch (auto-resolve all conflicts and CI failures) --------------------


async def test_resolve_all_resolves_code_conflicts_without_kind_or_union_limits(
    tmp_path: Path,
) -> None:
    """With ``merge.schedule.resolve_all`` enabled, conflicts in code files (outside
    ``resolve.kinds``) and resolutions that adapt code (outside ``union_only``) are
    resolved and pushed as the scheduler even when ``resolve.enabled`` is off."""
    from auto_maintainer.domain.snapshot import Mergeable

    h = await Harness.create(
        tmp_path,
        layer={
            "merge": {
                "enabled": True,
                "schedule": {
                    "resolve": {"enabled": False},
                    "resolve_all": True,
                },
            }
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        pr = _conflicting(h, path="src/core.py")
        adapted = "def run():\n    return adapted_behavior()\n"
        h.runner.on("fix", _resolving(adapted))
        await _schedule(h, 42)
        await h.settle()
        [fix] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
        assert fix.status == ActionStatus.EXECUTED
        assert fix.approver == "maria" and fix.post_as == "maria"
        publisher = await h.service.a.publisher_for_user("maria", None)  # type: ignore[misc]
        [pushed] = publisher.published
        assert pushed["message"].startswith("Merge main into #42")
        assert pushed["resolved"] == {"src/core.py": adapted}
        assert (await _phase(h, 42)).phase == "resolving"

        merged_in = Commit(
            sha="e" * 40, message=pushed["message"], author_login="maria"
        )
        h.forge.put_pr(
            pr.model_copy(
                update={
                    "head_sha": "e" * 40,
                    "mergeable": Mergeable.MERGEABLE,
                    "commits": [*pr.commits, merged_in],
                    "checks": _ci(42, "success", run=4201),
                }
            )
        )
        await h.emit(
            Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="e" * 40)
        )
        await h.settle()
        assert [w["number"] for w in h.forge.writes_of("merge")] == [42]
    finally:
        await h.close()


async def test_resolve_all_records_deleted_conflicted_file_and_pushes(
    tmp_path: Path,
) -> None:
    """With ``merge.schedule.resolve_all`` enabled, deleting a conflicted file during
    resolution records it in ``deleted`` and passes it to the publisher."""
    from auto_maintainer.domain.agents import AgentResult

    h = await Harness.create(
        tmp_path,
        layer={
            "merge": {
                "enabled": True,
                "schedule": {
                    "resolve": {"enabled": False},
                    "resolve_all": True,
                },
            }
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        removed = "docs/source-en/rst_source/extending/session_server_runner.rst"
        _conflicting(h, path=removed)

        def remove(task: Any) -> AgentResult:
            (Path(task.workdir) / removed).unlink()
            return AgentResult(runtime="scripted", ok=True, text=f"Removed {removed}.")

        h.runner.on("fix", remove)
        await _schedule(h, 42)
        await h.settle()
        [fix] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
        assert fix.status == ActionStatus.EXECUTED
        assert fix.action.payload["resolved"] == {}
        assert fix.action.payload["deleted"] == [removed]
        assert fix.action.payload["files"] == [removed]
        publisher = await h.service.a.publisher_for_user("maria", None)  # type: ignore[misc]
        [pushed] = publisher.published
        assert pushed["resolved"] == {}
        assert pushed["deleted"] == [removed]
    finally:
        await h.close()


async def test_resolve_all_still_refuses_conflicts_in_steering_files(
    tmp_path: Path,
) -> None:
    """Conflicts in agent instruction files are never resolved automatically, even
    with ``merge.schedule.resolve_all`` enabled."""
    h = await Harness.create(
        tmp_path,
        layer={"merge": {"enabled": True, "schedule": {"resolve_all": True}}},
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        _conflicting(h, path="AGENTS.md")
        h.service.a.workspace.merge_steering = ["AGENTS.md"]  # type: ignore[attr-defined]
        await _schedule(h, 42)
        await h.settle()
        failed = await _phase(h, 42)
        assert failed.phase == "failed"
        assert "files that steer coding agents conflict" in failed.detail
        assert not [t for t in h.runner.tasks if str(t.kind) == "fix"]
        assert not await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    finally:
        await h.close()


async def test_resolve_all_fixes_non_static_ci_failures_beyond_file_and_line_limits(
    tmp_path: Path,
) -> None:
    """With ``merge.schedule.resolve_all`` enabled, non-static CI failures (such as
    unit tests) are fixed and pushed as the scheduler regardless of ``fix.enabled``,
    culprit files, or ``fix.max_lines``."""
    from auto_maintainer.domain.agents import AgentResult

    h = await Harness.create(
        tmp_path,
        layer={
            "ci": {"required_workflows": ["CI"]},
            "merge": {
                "enabled": True,
                "schedule": {
                    "fix": {"enabled": False, "max_lines": 5},
                    "resolve_all": True,
                },
            },
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.runner.on(
            "ci_diagnose",
            lambda t: {
                "category": "pr_caused",
                "confidence": 0.9,
                "explanation": "unit test assertion failed",
            },
        )
        h.runner.on(
            "ci_root_cause",
            lambda t: {
                "causes": [
                    {
                        "jobs": ["unit"],
                        "failing": "tests/test_m.py::test_x",
                        "origin": "change",
                        "cause": "compute() returns None on empty input.",
                        "culprits": [{"path": "src/m42.py", "line": 10}],
                        "fix": "Handle empty input.",
                        "static": False,
                        "confidence": 0.9,
                    }
                ]
            },
        )

        def big_fix(task: Any) -> Any:
            if task.mode == "read_only":
                return {
                    "title": "fix: handle empty input in unit tests",
                    "summary": "Handled empty input and updated helper.",
                    "fixed": [{"id": "unit", "change": "added empty-input guard"}],
                }
            # Touches a file outside culprits and exceeds max_lines=5.
            target = task.workdir / "src" / "helper.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("".join(f"line_{i} = {i}\n" for i in range(20)))
            return AgentResult(runtime="scripted", ok=True, text="fixed unit test")

        h.runner.on("fix", big_fix)
        h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
        pr = _ready(42, "a" * 40, [_job(420, "unit", "failure", 4200, workflow="CI")])
        h.forge.put_pr(pr)
        await _schedule(h, 42)
        await h.settle()

        [work, _] = [t for t in h.runner.tasks if str(t.kind) == "fix"]
        assert "pushes it onto the PR's branch as maria" in work.prompt
        assert "static checks below" not in work.prompt
        [fix] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
        assert fix.status == ActionStatus.EXECUTED and fix.post_as == "maria"
        assert fix.action.payload["target"] == "branch"
        assert fix.action.payload["schedule_fix"] is True
        assert (await _phase(h, 42)).phase == "fixing"

        # Once the pushed commit passes CI, it merges cleanly.
        h.forge.put_pr(
            pr.model_copy(
                update={
                    "head_sha": "c" * 40,
                    "commits": [
                        *pr.commits,
                        Commit(
                            sha="c" * 40,
                            message="fix: handle empty input",
                            author_login="maria",
                        ),
                    ],
                    "checks": [_job(421, "unit", "success", 4201, workflow="CI")],
                }
            )
        )
        await h.emit(
            Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="c" * 40)
        )
        await h.settle()
        assert [w["number"] for w in h.forge.writes_of("merge")] == [42]
    finally:
        await h.close()


async def test_resolve_all_skips_pure_infra_ci_failures(tmp_path: Path) -> None:
    """Runner/infrastructure outages are not sent to ``fix_ci`` even with
    ``merge.schedule.resolve_all`` enabled."""
    h = await Harness.create(
        tmp_path,
        layer={
            "ci": {"required_workflows": ["CI"], "rerun": {"max_per_sha": 0}},
            "merge": {"enabled": True, "schedule": {"resolve_all": True}},
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.runner.on(
            "ci_diagnose",
            lambda t: {
                "category": "infra",
                "confidence": 0.95,
                "explanation": "runner lost connection",
            },
        )
        h.forge.job_logs[420] = "The hosted runner lost communication with the server\n"
        h.forge.put_pr(
            _ready(42, "a" * 40, [_job(420, "unit", "failure", 4200, workflow="CI")])
        )
        await _schedule(h, 42)
        await h.settle()
        assert (await _phase(h, 42)).phase == "failed"
        assert not [t for t in h.runner.tasks if str(t.kind) == "fix"]
        assert not await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    finally:
        await h.close()


@pytest.mark.parametrize("origin", ["unclear", "base", "flaky"])
async def test_resolve_all_skips_unclear_base_and_exhausted_flaky_failures(
    tmp_path: Path, origin: str
) -> None:
    """With ``merge.schedule.resolve_all`` enabled, failures whose root cause is
    ``unclear`` (such as an unexplained step timeout), ``base``, or ``flaky`` are
    never sent to ``fix_ci``."""
    h = await Harness.create(
        tmp_path,
        layer={
            "ci": {"required_workflows": ["CI"], "rerun": {"max_per_sha": 0}},
            "merge": {"enabled": True, "schedule": {"resolve_all": True}},
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.runner.on(
            "ci_diagnose",
            lambda t: {
                "category": "unknown",
                "confidence": 0.6,
                "explanation": "30-minute silent timeout in unrelated e2e test",
            },
        )
        h.runner.on(
            "ci_root_cause",
            lambda t: {
                "causes": [
                    {
                        "jobs": ["e2e-rocm"],
                        "failing": "e2e_rocm",
                        "origin": origin,
                        "cause": "Unrelated to this PR's diff; missing stack traces.",
                        "culprits": [{"path": "rlinf/scheduler/rendezvous.py"}],
                        "fix": "Rerun with extra diagnostics.",
                        "static": False,
                    }
                ]
            },
        )
        h.forge.job_logs[420] = "The action has timed out after 30 minutes.\n"
        h.forge.put_pr(
            _ready(
                42, "a" * 40, [_job(420, "e2e-rocm", "failure", 4200, workflow="CI")]
            )
        )
        await _schedule(h, 42)
        await h.settle()
        assert (await _phase(h, 42)).phase == "failed"
        assert not [t for t in h.runner.tasks if str(t.kind) == "fix"]
        assert not await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
    finally:
        await h.close()


async def test_resolve_all_demotes_out_of_scope_and_oversized_fixes_to_approvals(
    tmp_path: Path,
) -> None:
    """Even for a confirmed ``origin == 'change'`` failure, ``resolve_all`` never
    silently pushes edits to unrelated subsystems or oversized diffs (>120 lines);
    instead it proposes them under Approvals and routes the PR to the failure lane."""
    from auto_maintainer.domain.agents import AgentResult

    # Case 1: Agent edits an unrelated subsystem outside the PR's scope.
    h_scope = await Harness.create(
        tmp_path / "scope",
        layer={
            "ci": {"required_workflows": ["CI"]},
            "merge": {"enabled": True, "schedule": {"resolve_all": True}},
        },
    )
    try:
        await h_scope.service.a.user_tokens.set("maria", UserToken(token="m"))
        h_scope.forge.set_permission(REPO, "bob", Permission.WRITE)
        h_scope.runner.on(
            "ci_diagnose",
            lambda t: {
                "category": "pr_caused",
                "confidence": 0.9,
                "explanation": "test failed",
            },
        )
        h_scope.runner.on(
            "ci_root_cause",
            lambda t: {
                "causes": [
                    {
                        "jobs": ["unit"],
                        "failing": "tests/test_session_server.py::test_offload",
                        "origin": "change",
                        "cause": "offload path regression",
                        "culprits": [{"path": "session_server/payload.py", "line": 10}],
                        "fix": "Fix payload offload.",
                        "static": False,
                    }
                ]
            },
        )

        def unrelated_edit(task: Any) -> Any:
            if task.mode == "read_only":
                return {
                    "title": "fix(scheduler): tweak rendezvous",
                    "summary": "Speculative scheduler edit.",
                    "fixed": [{"id": "unit", "change": "edited scheduler"}],
                }
            target = task.workdir / "scheduler" / "rendezvous.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("timeout = 50\n")
            return AgentResult(runtime="scripted", ok=True, text="edited scheduler")

        h_scope.runner.on("fix", unrelated_edit)
        h_scope.forge.job_logs[420] = (
            "FAILED tests/test_session_server.py::test_offload\n"
        )
        pr = _ready(42, "a" * 40, [_job(420, "unit", "failure", 4200, workflow="CI")])
        pr = pr.model_copy(
            update={"files": [PrFile(path="session_server/payload.py", additions=20)]}
        )
        h_scope.forge.put_pr(pr)
        await _schedule(h_scope, 42)
        await h_scope.settle()

        [work, _] = [t for t in h_scope.runner.tasks if str(t.kind) == "fix"]
        assert "whatever causes it" not in work.prompt
        assert "NEVER modify unrelated subsystems" in work.prompt
        [fix] = await h_scope.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
        assert fix.status == ActionStatus.PROPOSED
        assert not fix.action.payload.get("schedule_fix")
        assert fix.action.draft_for == "maria"
        phase = await _phase(h_scope, 42)
        assert phase.phase == "failed" and "outside the PR's scope" in phase.detail
    finally:
        await h_scope.close()

    # Case 2: In-scope file, but diff exceeds RESOLVE_ALL_MAX_LINES (120 lines).
    h_size = await Harness.create(
        tmp_path / "size",
        layer={
            "ci": {"required_workflows": ["CI"]},
            "merge": {"enabled": True, "schedule": {"resolve_all": True}},
        },
    )
    try:
        await h_size.service.a.user_tokens.set("maria", UserToken(token="m"))
        h_size.forge.set_permission(REPO, "bob", Permission.WRITE)
        h_size.runner.on(
            "ci_diagnose",
            lambda t: {
                "category": "pr_caused",
                "confidence": 0.9,
                "explanation": "unit test failed",
            },
        )
        h_size.runner.on(
            "ci_root_cause",
            lambda t: {
                "causes": [
                    {
                        "jobs": ["unit"],
                        "failing": "tests/test_m.py::test_x",
                        "origin": "change",
                        "cause": "logic bug in src/m42.py",
                        "culprits": [{"path": "src/m42.py", "line": 10}],
                        "fix": "Fix src/m42.py.",
                        "static": False,
                    }
                ]
            },
        )

        def huge_edit(task: Any) -> Any:
            if task.mode == "read_only":
                return {
                    "title": "fix: massive rewrite",
                    "summary": "Rewrote 150 lines.",
                    "fixed": [{"id": "unit", "change": "rewrote module"}],
                }
            target = task.workdir / "src" / "m42.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("".join(f"+x_{i} = {i}\n" for i in range(150)))
            return AgentResult(runtime="scripted", ok=True, text="rewrote 150 lines")

        h_size.runner.on("fix", huge_edit)
        h_size.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
        h_size.forge.put_pr(
            _ready(42, "a" * 40, [_job(420, "unit", "failure", 4200, workflow="CI")])
        )
        await _schedule(h_size, 42)
        await h_size.settle()

        [fix] = await h_size.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
        assert fix.status == ActionStatus.PROPOSED
        assert not fix.action.payload.get("schedule_fix")
        phase = await _phase(h_size, 42)
        assert phase.phase == "failed" and "more than the 120" in phase.detail
    finally:
        await h_size.close()


async def test_resolve_all_never_auto_pushes_second_fix_for_same_failing_job(
    tmp_path: Path,
) -> None:
    """If the same CI job still fails after one ``resolve_all`` auto-push, the
    schedule stops auto-fixing and escalates to a maintainer instead of piling on
    a second speculative commit."""
    from auto_maintainer.domain.agents import AgentResult

    h = await Harness.create(
        tmp_path,
        layer={
            "ci": {"required_workflows": ["CI"]},
            "merge": {"enabled": True, "schedule": {"resolve_all": True}},
        },
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.runner.on(
            "ci_diagnose",
            lambda t: {
                "category": "pr_caused",
                "confidence": 0.9,
                "explanation": "unit test failed",
            },
        )
        h.runner.on(
            "ci_root_cause",
            lambda t: {
                "causes": [
                    {
                        "jobs": ["unit"],
                        "failing": "tests/test_m.py::test_x",
                        "origin": "change",
                        "cause": "bug in src/m42.py",
                        "culprits": [{"path": "src/m42.py", "line": 1}],
                        "fix": "Fix src/m42.py.",
                        "static": False,
                    }
                ]
            },
        )

        def small_fix(task: Any) -> Any:
            if task.mode == "read_only":
                return {
                    "title": "fix: guard empty input",
                    "summary": "Fixed src/m42.py.",
                    "fixed": [{"id": "unit", "change": "fixed"}],
                }
            target = task.workdir / "src" / "m42.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("value = 1\n")
            return AgentResult(runtime="scripted", ok=True, text="fixed")

        h.runner.on("fix", small_fix)
        h.forge.job_logs[420] = "FAILED tests/test_m.py::test_x\n"
        h.forge.job_logs[421] = "FAILED tests/test_m.py::test_x\n"
        pr = _ready(42, "a" * 40, [_job(420, "unit", "failure", 4200, workflow="CI")])
        h.forge.put_pr(pr)
        await _schedule(h, 42)
        await h.settle()

        # First fix auto-pushes cleanly.
        fixes1 = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
        assert len(fixes1) == 1
        assert fixes1[0].status == ActionStatus.EXECUTED
        assert fixes1[0].action.payload["target_jobs"] == ["unit"]

        # New head after auto-push still fails the exact same `unit` job -> must NOT
        # auto-push a second commit; routes cleanly to failure lane.
        h.forge.put_pr(
            pr.model_copy(
                update={
                    "head_sha": "b" * 40,
                    "commits": [
                        *pr.commits,
                        Commit(
                            sha="b" * 40,
                            message="fix: guard empty input",
                            author_login="maria",
                        ),
                    ],
                    "checks": [_job(421, "unit", "failure", 4201, workflow="CI")],
                }
            )
        )
        await h.emit(
            Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
        )
        await h.settle()

        fixes2 = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
        assert len(fixes2) == 1
        assert (await _phase(h, 42)).phase == "failed"
    finally:
        await h.close()


async def test_resolve_all_still_proposes_without_auto_push_on_automatic_schedule(
    tmp_path: Path,
) -> None:
    """Hard identity rules stay intact with ``resolve_all``: an automatic schedule
    never pushes an agent's resolution or fix as the scheduler without approval."""
    h = await Harness.create(
        tmp_path,
        layer={"merge": {"enabled": True, "schedule": {"resolve_all": True}}},
    )
    try:
        await h.service.a.user_tokens.set("maria", UserToken(token="m"))
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        _conflicting(h, path="src/core.py")
        h.runner.on("fix", _resolving("def run():\n    return 1\n"))
        await _schedule(h, 42, auto=True)
        await h.settle()
        [fix] = await h.store.list_actions(repo=REPO, kinds=[ActionKind.PR_FIX])
        assert fix.status == ActionStatus.PROPOSED and fix.action.draft_for == "maria"
    finally:
        await h.close()


async def test_resolve_all_switch_toggled_through_config_gate(
    harness: Harness, tmp_path: Path
) -> None:
    """``merge.schedule.resolve_all`` defaults to off, is exposed on the Merge page
    view, and toggles through the configuration gate."""
    h = harness
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _as(app, "maria") as maria:
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert view["resolve_all"] is False
        assert view["merging"]["resolve_all"] is False

        saved = await maria.put(
            f"/api/merge-schedule/{REPO}/settings", json={"resolve_all": True}
        )
        assert saved.status_code == 200 and saved.json()["applied"], saved.text
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert view["resolve_all"] is True
        assert view["merging"]["resolve_all"] is True

        saved_off = await maria.put(
            f"/api/merge-schedule/{REPO}/merging", json={"resolve_all": False}
        )
        assert saved_off.status_code == 200 and saved_off.json()["applied"]
        view = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
        assert view["resolve_all"] is False

    async with _as(app, "bob") as bob:
        proposed = await bob.put(
            f"/api/merge-schedule/{REPO}/settings", json={"resolve_all": True}
        )
        assert proposed.status_code == 200 and not proposed.json()["applied"]


async def test_updating_waits_for_new_head_when_behind_base_reads_false(
    harness: Harness,
) -> None:
    """An asynchronous ``pr.update_branch`` (HTTP 202) stays in ``updating`` until
    the new head lands, even if ``behind_base`` temporarily reads false before the
    head moves (whether CI needs to start or already passed at the old head)."""
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, [], labels=[], behind_base=True))
    update = h.forge.update_branch

    async def async_update_clears_behind(repo, number, *args, **kwargs):  # type: ignore[no-untyped-def]
        out = await update(repo, number, *args, **kwargs)
        pr = await h.forge.get_pr(repo, number)
        assert pr is not None
        h.forge.put_pr(pr.model_copy(update={"behind_base": False}))
        return out

    h.forge.update_branch = async_update_clears_behind  # type: ignore[method-assign]
    await _schedule(h, 42)
    await h.settle()
    assert [w["number"] for w in h.forge.writes_of("update_branch")] == [42]
    assert not h.forge.writes_of("add_labels"), "must not start CI at the old head"
    assert (await _phase(h, 42)).phase == "updating"

    # Even if checks already passed at the old head while behind_base is false,
    # it must not merge at the old head while the base merge is still landing.
    pr = await h.forge.get_pr(REPO, 42)
    assert pr is not None
    h.forge.put_pr(pr.model_copy(update={"checks": _ci(42, "success")}))
    await h.emit(Event(kind=EventKind.CHECKS_COMPLETED, repo=REPO, number=42))
    await h.settle()
    assert not h.forge.writes_of("merge"), "must not merge at the old head"
    assert (await _phase(h, 42)).phase == "updating"

    # Once the base merge lands, the schedule moves to the new head and starts CI.
    pr = await h.forge.get_pr(REPO, 42)
    assert pr is not None
    merged_in = Commit(
        sha="b" * 40, message="Merge branch 'main' into x", author_login="maria"
    )
    h.forge.put_pr(
        pr.model_copy(
            update={
                "head_sha": "b" * 40,
                "behind_base": False,
                "commits": [*pr.commits, merged_in],
                "checks": [],
            }
        )
    )
    await h.emit(
        Event(kind=EventKind.PR_SYNCHRONIZED, repo=REPO, number=42, sha="b" * 40)
    )
    await h.settle()
    [label] = [w for w in h.forge.writes_of("add_labels") if w["number"] == 42]
    assert label["labels"] == ["run-ci"]
    assert (await _phase(h, 42)).phase == "starting"
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40 and not arm.unseen


async def test_superseded_schedule_step_continues_on_new_head(
    harness: Harness,
) -> None:
    """When the head moves before a scheduled step executes, the actuator marks it
    ``superseded`` and emits ``action.failed``; merge scheduling does not send the
    PR to the failure lane (or block it) and instead continues on the new head."""
    h = harness
    h.forge.put_pr(_ready(42, "a" * 40, [], labels=[]))
    execute = h.service.actuator.execute
    moved = False

    async def move_head_before_label(action_id: str, approver: str | None = None):  # type: ignore[no-untyped-def]
        nonlocal moved
        rec = await h.store.get_action(action_id)
        if (
            not moved
            and rec is not None
            and rec.action.kind == ActionKind.LABEL_CI_GATE
        ):
            moved = True
            pr = await h.forge.get_pr(REPO, 42)
            assert pr is not None
            h.forge.put_pr(
                pr.model_copy(
                    update={
                        "head_sha": "b" * 40,
                        "commits": [
                            *pr.commits,
                            Commit(
                                sha="b" * 40,
                                message="Merge branch 'main' into x",
                                author_login="maria",
                            ),
                        ],
                    }
                )
            )
        return await execute(action_id, approver)

    h.service.actuator.execute = move_head_before_label  # type: ignore[method-assign]
    await _schedule(h, 42)
    await h.settle()

    labels = await h.store.list_actions(
        repo=REPO, number=42, kinds=[ActionKind.LABEL_CI_GATE]
    )
    statuses = {(r.action.head_sha, r.status) for r in labels}
    assert ("a" * 40, ActionStatus.SUPERSEDED) in statuses
    assert ("b" * 40, ActionStatus.EXECUTED) in statuses
    assert (await _phase(h, 42)).phase == "starting"
    arm = await h.store.get_arm(REPO, 42)
    assert arm is not None and arm.sha == "b" * 40
    assert not any(
        n.action.payload.get("event") == "merge.failed"
        for n in await h.store.list_actions(
            repo=REPO, number=42, kinds=[ActionKind.NOTIFY]
        )
    )


async def test_superseded_merge_step_continues_on_new_head(
    harness: Harness,
) -> None:
    """A ``pr.merge`` step superseded because the head moved continues on the new
    head instead of marking the PR blocked."""
    h = harness
    execute = h.service.actuator.execute
    h.forge.put_pr(_ready(43, "c" * 40, _ci(43, "success")))
    moved_merge = False

    async def move_head_before_merge(action_id: str, approver: str | None = None):  # type: ignore[no-untyped-def]
        nonlocal moved_merge
        rec = await h.store.get_action(action_id)
        if (
            not moved_merge
            and rec is not None
            and rec.action.number == 43
            and rec.action.kind == ActionKind.PR_MERGE
        ):
            moved_merge = True
            pr = await h.forge.get_pr(REPO, 43)
            assert pr is not None
            h.forge.put_pr(
                pr.model_copy(
                    update={
                        "head_sha": "d" * 40,
                        "labels": [],
                        "checks": [],
                        "commits": [
                            *pr.commits,
                            Commit(sha="d" * 40, message="fix", author_login="alice"),
                        ],
                    }
                )
            )
        return await execute(action_id, approver)

    h.service.actuator.execute = move_head_before_merge  # type: ignore[method-assign]
    await _schedule(h, 43)
    await h.settle()

    [merge_rec] = await h.store.list_actions(
        repo=REPO, number=43, kinds=[ActionKind.PR_MERGE]
    )
    assert merge_rec.status == ActionStatus.SUPERSEDED
    assert (await _phase(h, 43)).phase == "starting"
    arm_43 = await h.store.get_arm(REPO, 43)
    assert arm_43 is not None and arm_43.sha == "d" * 40
    assert [w for w in h.forge.writes_of("add_labels") if w["number"] == 43]


async def test_merge_schedule_api_blocks_unapproved_codeowners_under_changes_requested(
    tmp_path: Path,
) -> None:
    """End-to-end check on ``GET`` and ``POST /api/repos/{repo}/merge-schedule``:
    even when ``no_changes_requested`` is omitted from ``merge.schedule.ready``, a PR
    whose CODEOWNERS have not approved stays in ``not_ready`` (not ``candidates``)
    and non-force scheduling is refused with 409 naming the missing code owners."""
    h = await Harness.create(
        tmp_path,
        layer={
            "extends": ["github-actions"],
            "merge": {
                "enabled": True,
                "schedule": {
                    "ready": [
                        "approvals",
                        "threads_resolved",
                        "not_draft",
                        "no_blocking_labels",
                        "hygiene",
                    ]
                },
            },
        },
    )
    try:
        h.forge.repos[REPO] = RepoInfo(
            name=REPO,
            required_approvals=1,
            requires_code_owner_reviews=True,
        )
        h.forge.files[(REPO, ".github/CODEOWNERS")] = (
            "/.github @andylin-hao\n/rlinf/models @guozhen1997\n"
        )
        h.forge.set_permission(REPO, "qurakchin", Permission.WRITE)
        h.forge.set_permission(REPO, "guozhen1997", Permission.ADMIN)
        h.forge.set_permission(REPO, "andylin-hao", Permission.ADMIN)
        from auto_maintainer.domain.snapshot import Mergeable

        pr = make_pr(
            number=1717,
            sha="a" * 40,
            mergeable=Mergeable.MERGEABLE,
            files=[
                PrFile(path=".github/workflows/ci.yml"),
                PrFile(path="rlinf/models/pi0.py"),
            ],
            reviews=[
                Review(id=1, author="qurakchin", state=ReviewEventState.APPROVED),
                Review(
                    id=2,
                    author="guozhen1997",
                    state=ReviewEventState.CHANGES_REQUESTED,
                ),
            ],
            review_decision="CHANGES_REQUESTED",
        )
        h.forge.put_pr(pr)
        await h.store.save_snapshot(pr)

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _as(app, "maria") as maria:
            page = (await maria.get(f"/api/merge-schedule/{REPO}/view")).json()
            assert [r["number"] for r in page["candidates"]] == []
            [row] = [r for r in page["not_ready"] if r["number"] == 1717]
            assert any(
                "andylin-hao, guozhen1997" in reason for reason in row["reasons"]
            )

            attempt = await maria.post(
                f"/api/merge-schedule/{REPO}/schedule", json={"number": 1717}
            )
            assert attempt.status_code == 409
            assert "andylin-hao, guozhen1997" in attempt.json()["detail"]
    finally:
        await h.close()
