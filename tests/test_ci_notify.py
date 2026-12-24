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

"""Proactive Feishu DM notifications to maintainers for actionable and failing CI."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from auto_maintainer.domain.ci_notify import (
    FailedCheckSummary,
    approval_dedupe_key,
    approval_settle_delay,
    build_feishu_ci_actionable_card,
    build_feishu_ci_failure_card,
    effective_schedulable_ci_state,
    extract_log_error_line,
    failing_checks_for_alert,
    failure_dedupe_key,
    is_blocked_by_forge_rules,
    is_ready_for_ci_gate,
    summarize_failed_check,
)
from auto_maintainer.domain.dispatch import MemberDispatchProfile
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.governance import Governance, Member, Role
from auto_maintainer.domain.merge_gate import GateItem, GateResult, MergeArm
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.profile import Ci, CiStart, Labels, RepoProfile
from auto_maintainer.domain.records import CiObservation, JobStatus, RootCause
from auto_maintainer.domain.run_ci import ci_view
from auto_maintainer.domain.settings import UserToken
from auto_maintainer.domain.snapshot import (
    CheckConclusion,
    CheckRun,
    CheckStatus,
    Mergeable,
    PrFile,
    PrState,
    RepoInfo,
    Review,
    ReviewEventState,
)
from auto_maintainer.profiles.governance import governance_path, render
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

REPO = "acme/widget"
T0 = datetime(2026, 6, 10, 9, 0, tzinfo=UTC)
T1 = datetime(2026, 6, 10, 10, 0, tzinfo=UTC)


def _check(
    cid: int,
    name: str,
    status: CheckStatus,
    conclusion: CheckConclusion | None = None,
    *,
    run_id: int | None = 100,
    workflow: str | None = "CI Test",
    attempt: int = 1,
    details_url: str | None = None,
    summary: str | None = None,
) -> CheckRun:
    return CheckRun(
        id=cid,
        name=name,
        workflow=workflow,
        status=status,
        conclusion=conclusion,
        run_id=run_id,
        run_attempt=attempt,
        details_url=details_url,
        summary=summary,
    )


def _held(
    cid: int,
    run_id: int,
    workflow: str = "CI Test",
    details_url: str | None = None,
) -> CheckRun:
    return _check(
        cid,
        workflow,
        CheckStatus.QUEUED,
        CheckConclusion.ACTION_REQUIRED,
        run_id=run_id,
        workflow=workflow,
        details_url=details_url,
    )


def _card_md(card: dict[str, Any]) -> str:
    return "\n".join(str(el.get("content") or "") for el in card.get("elements") or [])


@contextlib.asynccontextmanager
async def _client(
    h: Harness, data_dir: Path, login: str = "maria"
) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(h.service, data_dir=data_dir, allow_dev_login=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as c:
        await c.get(f"/auth/dev?login={login}")
        c.headers["x-am-csrf"] = c.cookies.get("am_csrf") or ""
        yield c


# -- unit tests: pure domain helpers & card builders -----------------------------------


def test_is_ready_for_ci_gate_rules() -> None:
    profile = RepoProfile(
        repo=REPO,
        labels=Labels(
            roles={"ci_gate": "run-ci", "changes_requested": "changes-requested"}
        ),
        ci=Ci(start=CiStart(gate_jobs=["check-changes"], summary_jobs=["ci-finish"])),
    )

    clean = make_pr(number=10, labels=[])
    assert is_ready_for_ci_gate(
        clean, profile, ci_view(clean, "run-ci", profile.ci.start)
    )

    # Draft PR -> not ready.
    draft = make_pr(number=11, is_draft=True, labels=[])
    assert not is_ready_for_ci_gate(
        draft, profile, ci_view(draft, "run-ci", profile.ci.start)
    )

    # Conflicting PR -> not ready.
    conflicting = make_pr(number=12, mergeable=Mergeable.CONFLICTING, labels=[])
    assert not is_ready_for_ci_gate(
        conflicting, profile, ci_view(conflicting, "run-ci", profile.ci.start)
    )

    # Blocking role label -> not ready.
    blocked_label = make_pr(number=13, labels=["changes-requested"])
    assert not is_ready_for_ci_gate(
        blocked_label, profile, ci_view(blocked_label, "run-ci", profile.ci.start)
    )

    # Active CHANGES_REQUESTED review -> not ready; superseded by APPROVED -> ready.
    cr = make_pr(
        number=14,
        reviews=[
            Review(
                id=1,
                author="bob",
                state=ReviewEventState.CHANGES_REQUESTED,
                submitted_at=T0,
            )
        ],
    )
    assert not is_ready_for_ci_gate(
        cr, profile, ci_view(cr, "run-ci", profile.ci.start)
    )
    cr_approved = make_pr(
        number=14,
        reviews=[
            Review(
                id=1,
                author="bob",
                state=ReviewEventState.CHANGES_REQUESTED,
                submitted_at=T0,
            ),
            Review(
                id=2,
                author="bob",
                state=ReviewEventState.APPROVED,
                submitted_at=T1,
            ),
        ],
    )
    assert is_ready_for_ci_gate(
        cr_approved, profile, ci_view(cr_approved, "run-ci", profile.ci.start)
    )

    # Gate job failure does not block readiness; real lint failure does.
    gate_fail = make_pr(
        number=15,
        checks=[
            _check(
                1,
                "check-changes",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=50,
            )
        ],
    )
    assert is_ready_for_ci_gate(
        gate_fail, profile, ci_view(gate_fail, "run-ci", profile.ci.start)
    )
    lint_fail = make_pr(
        number=16,
        checks=[
            _check(
                2,
                "ruff",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=51,
                workflow="Lint",
            )
        ],
    )
    assert not is_ready_for_ci_gate(
        lint_fail, profile, ci_view(lint_fail, "run-ci", profile.ci.start)
    )

    # Already has gate label -> not gated.
    labeled = make_pr(number=17, labels=["run-ci"])
    assert not is_ready_for_ci_gate(
        labeled, profile, ci_view(labeled, "run-ci", profile.ci.start)
    )


def test_failing_checks_and_dedupe_keys() -> None:
    profile = RepoProfile(
        repo=REPO,
        ci=Ci(
            cancelled_is_failure=False,
            start=CiStart(
                gate_jobs=["check-changes"],
                summary_jobs=["ci-finish"],
                optional_checks=["dco"],
            ),
        ),
    )
    pr = make_pr(
        number=20,
        checks=[
            _check(
                1,
                "check-changes",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=10,
                workflow="Gate",
            ),
            _check(
                2,
                "dco",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=11,
                workflow="DCO",
            ),
            _check(
                3,
                "unit-a",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=20,
                workflow="Unit",
                attempt=1,
            ),
            _check(
                4,
                "unit-b",
                CheckStatus.COMPLETED,
                CheckConclusion.FAILURE,
                run_id=20,
                workflow="Unit",
                attempt=1,
            ),
            _check(
                5,
                "slow",
                CheckStatus.COMPLETED,
                CheckConclusion.CANCELLED,
                run_id=21,
                workflow="Slow",
                attempt=1,
            ),
        ],
    )
    view = ci_view(pr, None, profile.ci.start)
    failed = failing_checks_for_alert(pr, profile, view)
    assert [c.name for c in failed] == ["unit-a", "unit-b"]

    # Both jobs share run 20 attempt 1 -> same dedupe key as single job from run 20 attempt 1.
    k_one = failure_dedupe_key(pr.head_sha, [failed[0]])
    k_both = failure_dedupe_key(pr.head_sha, failed)
    assert k_one == k_both

    # Attempt 2 (retry/rerun) of run 20 keeps the SAME dedupe key so retries do not spam.
    rerun_fail = _check(
        6,
        "unit-a",
        CheckStatus.COMPLETED,
        CheckConclusion.FAILURE,
        run_id=20,
        attempt=2,
    )
    assert failure_dedupe_key(pr.head_sha, [rerun_fail]) == k_both
    # A new commit SHA produces a new dedupe key.
    assert failure_dedupe_key("b" * 40, [rerun_fail]) != k_both

    # cancelled_is_failure includes cancelled checks.
    profile_cancel = profile.model_copy(
        update={"ci": profile.ci.model_copy(update={"cancelled_is_failure": True})}
    )
    failed_with_cancel = failing_checks_for_alert(pr, profile_cancel, view)
    assert [c.name for c in failed_with_cancel] == ["unit-a", "unit-b", "slow"]

    assert approval_dedupe_key("abc", [300, 100, 300]) == "abc:100,300"


def test_summarize_failed_check_priority_and_secret_redaction() -> None:
    chk = _check(
        1,
        "unit-tests",
        CheckStatus.COMPLETED,
        CheckConclusion.FAILURE,
        summary="Process failed with token ghp_1234567890abcdefghijklmnopqrstuvwxyz1234",
        details_url="https://github.com/acme/widget/actions/runs/100/job/1",
    )

    # 1. Check summary fallback redacts secret tokens.
    s_from_summary = summarize_failed_check(chk)
    assert "ghp_" not in s_from_summary.summary
    assert "Process failed" in s_from_summary.summary

    # 2. Log excerpt picks high-signal FAILED/AssertionError line and strips ANSI/timestamp.
    chk_no_summary = chk.model_copy(update={"summary": None})
    log = (
        "2026-06-10T09:00:01.123Z setup ok\n"
        "2026-06-10T09:00:05.456Z \x1b[31mFAILED tests/test_math.py::test_add - AssertionError: 1 != 2\x1b[0m\n"
        "2026-06-10T09:00:06.000Z done\n"
    )
    s_from_log = summarize_failed_check(chk_no_summary, log_text=log)
    assert "FAILED tests/test_math.py::test_add" in s_from_log.summary
    assert "\x1b[" not in s_from_log.summary

    # 3. Recorded CiObservation explanation beats summary/log.
    obs_exp = CiObservation(
        repo=REPO,
        number=1,
        sha="a" * 40,
        check_id=1,
        check_name="unit-tests",
        category="flaky",
        explanation="network timeout fetching wheel",
    )
    s_from_obs = summarize_failed_check(chk, observation=obs_exp, log_text=log)
    assert s_from_obs.summary == "[flaky] network timeout fetching wheel"

    # 4. Recorded RootCause beats explanation.
    obs_rc = obs_exp.model_copy(
        update={
            "root_cause": RootCause(
                jobs=["unit-tests"],
                failing="test_add",
                origin="change",
                cause="off-by-one in add()",
            )
        }
    )
    s_from_rc = summarize_failed_check(chk, observation=obs_rc, log_text=log)
    assert s_from_rc.summary == "[change] test_add: off-by-one in add()"

    assert extract_log_error_line("   \n---\n") == ""


def test_feishu_ci_card_builders_zh_and_en() -> None:
    pr = make_pr(number=42, title="Fix shape bug", author="contrib")

    # Actionable gated card
    gated_zh = build_feishu_ci_actionable_card(
        pr,
        kind="gated",
        gate_label="run-ci",
        dashboard_url="https://am.local/pr/acme/widget/42",
        language="zh",
    )
    assert gated_zh["header"]["template"] == "turquoise"
    md_g = _card_md(gated_zh)
    assert pr.url in md_g
    assert "`run-ci`" in md_g
    assert "https://am.local/pr/acme/widget/42" in md_g

    # Actionable approval card (English)
    appr_en = build_feishu_ci_actionable_card(
        pr,
        kind="approval",
        workflows=["CI Test", "Docs"],
        approve_url="https://github.com/acme/widget/actions/runs/501",
        note="PR modifies .github/workflows/",
        language="en",
    )
    assert appr_en["header"]["template"] == "orange"
    md_a = _card_md(appr_en)
    assert pr.url in md_a
    assert "`CI Test`" in md_a
    assert "https://github.com/acme/widget/actions/runs/501" in md_a
    assert ".github/workflows/" in md_a

    # Failure card with >5 failures truncates cleanly
    items = [
        FailedCheckSummary(
            name=f"job-{i}",
            workflow="CI Test",
            conclusion="failure",
            details_url=f"https://github.com/acme/widget/runs/{i}",
            summary=f"AssertionError in test_{i}",
        )
        for i in range(7)
    ]
    fail_zh = build_feishu_ci_failure_card(pr, items, language="zh")
    assert fail_zh["header"]["template"] == "red"
    md_f = _card_md(fail_zh)
    assert pr.url in md_f
    assert "job-0" in md_f
    assert "AssertionError in test_0" in md_f
    assert "另有 2 项失败检查" in md_f

    fail_en = build_feishu_ci_failure_card(pr, items[:1], language="en")
    assert "CI Failure Alert" in fail_en["header"]["title"]["content"]
    assert pr.url in _card_md(fail_en)


# -- end-to-end flow tests with Harness ------------------------------------------------


async def _bind_members(h: Harness) -> None:
    """Configure Feishu app and bind a maintainer, an OOO maintainer, and a viewer."""
    h.feishu.app_configured = True
    h.forge.set_permission(REPO, "maria", Permission.ADMIN)
    h.forge.set_permission(REPO, "bob", Permission.ADMIN)
    h.forge.set_permission(REPO, "viewer1", Permission.READ)
    await h.service.store.save_member_dispatch(
        MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
    )
    await h.service.store.save_member_dispatch(
        MemberDispatchProfile(
            repo=REPO,
            login="bob",
            feishu_open_id="ou_bob",
            ooo_until="2099-12-31",
        )
    )
    await h.service.store.save_member_dispatch(
        MemberDispatchProfile(repo=REPO, login="viewer1", feishu_open_id="ou_viewer")
    )


async def test_proactive_dm_for_gated_ci_dedupes_and_filters_recipients(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {
                "roles": {
                    "ci_gate": "run-ci",
                    "changes_requested": "changes-requested",
                }
            }
        },
    )
    try:
        await _bind_members(h)
        # Unapproved PR is NOT in the Merge Schedule's "Ready to schedule" queue -> NO DM!
        unapproved = make_pr(number=101, title="Add env support", labels=[])
        h.forge.put_pr(unapproved)
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_OPENED,
                repo=REPO,
                number=101,
                sha=unapproved.head_sha,
            )
        )
        await h.settle()
        assert h.feishu.sent_user_cards == []

        # Once approved by a writer/maintainer, it enters the schedulable queue -> DM fires!
        pr = unapproved.model_copy(
            update={
                "reviews": [
                    Review(
                        id=1,
                        author="maria",
                        state=ReviewEventState.APPROVED,
                        submitted_at=T0,
                    )
                ]
            }
        )
        h.forge.put_pr(pr)
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=101,
                sha=pr.head_sha,
            )
        )
        await h.settle()

        # Only active maintainer maria receives the DM (not OOO bob, not viewer1).
        assert [dest for dest, _ in h.feishu.sent_user_cards] == ["ou_maria"]
        card = h.feishu.sent_user_cards[0][1]
        assert "101" in card["header"]["title"]["content"]
        md = _card_md(card)
        assert pr.url in md
        assert "`run-ci`" in md

        # Pushing another commit while still missing run-ci does not spam a duplicate DM.
        pr2 = pr.model_copy(update={"head_sha": "b" * 40})
        h.forge.put_pr(pr2)
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_SYNCHRONIZED,
                repo=REPO,
                number=101,
                sha=pr2.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1

        # Adding run-ci clears the gated marker; removing it later alerts again.
        pr3 = pr2.model_copy(update={"labels": ["run-ci"]})
        h.forge.put_pr(pr3)
        await h.service.bus.publish(
            Event(kind=EventKind.PR_LABELED, repo=REPO, number=101, sha=pr3.head_sha)
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1

        pr4 = pr2.model_copy(update={"labels": []})
        h.forge.put_pr(pr4)
        await h.service.bus.publish(
            Event(kind=EventKind.PR_LABELED, repo=REPO, number=101, sha=pr4.head_sha)
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 2

        # Audit entry recorded.
        audits = await h.service.store.list_audit(repo=REPO, limit=20)
        assert any(a.kind == "ci_notify" and a.number == 101 for a in audits)
    finally:
        await h.close()


async def test_proactive_dm_respects_governance_maintainers(tmp_path: Path) -> None:
    h = await Harness.create(
        tmp_path,
        layer={"labels": {"roles": {"ci_gate": "run-ci"}}},
    )
    try:
        gov = Governance(
            repo=REPO,
            roles=[
                Role(id="maintainer", name="Maintainer", level=2, maintains=True),
                Role(id="reviewer", name="Reviewer", level=1, maintains=False),
            ],
            members=[
                Member(login="lead", role="maintainer"),
                Member(login="rev", role="reviewer"),
            ],
        )
        h.memory.files[governance_path(REPO)] = render(gov)
        h.feishu.app_configured = True
        h.forge.set_permission(REPO, "lead", Permission.WRITE)
        h.forge.set_permission(REPO, "rev", Permission.ADMIN)
        await h.service.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="lead", feishu_open_id="ou_lead")
        )
        await h.service.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="rev", feishu_open_id="ou_rev")
        )

        pr = make_pr(
            number=102,
            title="Feature X",
            labels=[],
            reviews=[
                Review(
                    id=1,
                    author="lead",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
        )
        h.forge.put_pr(pr)
        await h.service.bus.publish(
            Event(kind=EventKind.PR_OPENED, repo=REPO, number=102, sha=pr.head_sha)
        )
        await h.settle()

        assert [dest for dest, _ in h.feishu.sent_user_cards] == ["ou_lead"]
    finally:
        await h.close()


async def test_proactive_dm_for_held_fork_approval_and_auto_approve_interaction(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "ci": {
                "start": {
                    "auto_approve": {
                        "enabled": True,
                        "by": "maria",
                        "when": ["known_contributor"],
                        "allow_workflow_changes": False,
                    }
                }
            },
            "policy": {"ci.approve_run": {"level": "auto"}},
        },
    )
    try:
        await _bind_members(h)
        await h.service.a.user_tokens.set(  # type: ignore[union-attr]
            "maria", UserToken(token="tok-maria")
        )

        # PR #201 from known contributor without workflow changes (auto-armed) ->
        # auto-approved, NO manual DM!
        pr_auto = make_pr(
            number=201,
            author="regular",
            author_association="CONTRIBUTOR",
            checks=[_held(1, 501, workflow="CI Test")],
        )
        h.forge.put_pr(pr_auto)
        await h.service.store.save_arm(
            MergeArm(
                repo=REPO,
                number=201,
                sha=pr_auto.head_sha,
                armed_by="maria",
                armed_at=T0,
                armer_permission=Permission.ADMIN,
                auto=True,
            )
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_UPDATED,
                repo=REPO,
                number=201,
                sha=pr_auto.head_sha,
            )
        )
        await h.settle()
        assert h.feishu.sent_user_cards == []

        # PR #202 edits .github/workflows/ -> NOT scheduled in Merge Schedule -> NO DM!
        pr_wf = make_pr(
            number=202,
            author="regular",
            author_association="CONTRIBUTOR",
            files=[PrFile(path=".github/workflows/ci.yml", additions=5)],
            checks=[
                _held(
                    2,
                    502,
                    workflow="CI Test",
                    details_url="https://github.com/acme/widget/actions/runs/502",
                )
            ],
        )
        h.forge.put_pr(pr_wf)
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_UPDATED,
                repo=REPO,
                number=202,
                sha=pr_wf.head_sha,
            )
        )
        await h.settle()
        assert h.feishu.sent_user_cards == []

        # Once PR #202 IS scheduled (auto-armed), auto_approve skips -> maintainers ARE DM'd!
        await h.service.store.save_arm(
            MergeArm(
                repo=REPO,
                number=202,
                sha=pr_wf.head_sha,
                armed_by="maria",
                armed_at=T0,
                armer_permission=Permission.ADMIN,
                auto=True,
            )
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_UPDATED,
                repo=REPO,
                number=202,
                sha=pr_wf.head_sha,
            )
        )
        await h.settle()

        assert [dest for dest, _ in h.feishu.sent_user_cards] == ["ou_maria"]
        md = _card_md(h.feishu.sent_user_cards[0][1])
        assert pr_wf.url in md
        assert "`CI Test`" in md
        assert "https://github.com/acme/widget/actions/runs/502" in md
        assert ".github/workflows/" in md

        # Duplicate CHECKS_UPDATED — and even a second staggered held workflow run
        # arriving for the SAME head_sha — does NOT resend a second DM.
        pr_wf_second = pr_wf.model_copy(
            update={
                "checks": [
                    *pr_wf.checks,
                    _held(
                        22,
                        522,
                        workflow="Simulator CI",
                        details_url="https://github.com/acme/widget/actions/runs/522",
                    ),
                ]
            }
        )
        h.forge.put_pr(pr_wf_second)
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_UPDATED,
                repo=REPO,
                number=202,
                sha=pr_wf.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1

        # Manually armed PR does not alert on held approval; auto-armed PR does.
        pr_manual_arm = make_pr(
            number=203,
            author="firsttimer",
            author_association="FIRST_TIME_CONTRIBUTOR",
            checks=[_held(3, 503, workflow="CI Test")],
        )
        h.forge.put_pr(pr_manual_arm)
        await h.service.store.save_arm(
            MergeArm(
                repo=REPO,
                number=203,
                sha=pr_manual_arm.head_sha,
                armed_by="maria",
                armed_at=T0,
                armer_permission=Permission.ADMIN,
                auto=False,
            )
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_UPDATED,
                repo=REPO,
                number=203,
                sha=pr_manual_arm.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1

        pr_auto_arm = make_pr(
            number=204,
            author="firsttimer",
            author_association="FIRST_TIME_CONTRIBUTOR",
            checks=[_held(4, 504, workflow="CI Test")],
        )
        h.forge.put_pr(pr_auto_arm)
        await h.service.store.save_arm(
            MergeArm(
                repo=REPO,
                number=204,
                sha=pr_auto_arm.head_sha,
                armed_by="maria",
                armed_at=T0,
                armer_permission=Permission.ADMIN,
                auto=True,
            )
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_UPDATED,
                repo=REPO,
                number=204,
                sha=pr_auto_arm.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 2
        assert pr_auto_arm.url in _card_md(h.feishu.sent_user_cards[1][1])
    finally:
        await h.close()


async def test_proactive_dm_for_ci_failure_with_summary_dedupe_and_rerun(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "ci": {
                "start": {
                    "gate_jobs": ["check-changes"],
                    "summary_jobs": ["ci-finish"],
                    "optional_checks": ["dco"],
                }
            },
        },
    )
    try:
        await _bind_members(h)
        h.forge.job_logs[301] = (
            "2026-06-10T09:00:00Z collecting ...\n"
            "2026-06-10T09:00:02Z FAILED tests/test_env.py::test_step - RuntimeError: shape mismatch\n"
        )

        # Unscheduled PR with failing CI must NOT trigger a CI failure DM.
        pr = make_pr(
            number=301,
            title="Refactor env step",
            labels=[],
            checks=[
                _check(
                    300,
                    "check-changes",
                    CheckStatus.COMPLETED,
                    CheckConclusion.FAILURE,
                    run_id=800,
                    workflow="CI Test",
                ),
                _check(
                    301,
                    "unit-tests",
                    CheckStatus.COMPLETED,
                    CheckConclusion.FAILURE,
                    run_id=801,
                    workflow="Lint & Unit",
                    attempt=1,
                    details_url="https://github.com/acme/widget/actions/runs/801/job/301",
                ),
            ],
        )
        h.forge.put_pr(pr)
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=301,
                sha=pr.head_sha,
            )
        )
        await h.settle()
        assert h.feishu.sent_user_cards == []

        # Once scheduled (armed), failing CI sends the failure DM (not gated DM).
        await h.service.store.save_arm(
            MergeArm(
                repo=REPO,
                number=301,
                sha=pr.head_sha,
                armed_by="maria",
                armed_at=T0,
                armer_permission=Permission.ADMIN,
            )
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=301,
                sha=pr.head_sha,
            )
        )
        await h.settle()

        assert len(h.feishu.sent_user_cards) == 1
        dest, card = h.feishu.sent_user_cards[0]
        assert dest == "ou_maria"
        assert card["header"]["template"] == "red"
        md = _card_md(card)
        assert pr.url in md
        assert "unit-tests" in md
        assert "check-changes" not in md
        assert (
            "FAILED tests/test_env.py::test_step - RuntimeError: shape mismatch" in md
        )

        # Second job failing in the same workflow run & attempt does NOT spam another DM.
        pr_more = pr.model_copy(
            update={
                "checks": [
                    *pr.checks,
                    _check(
                        302,
                        "unit-tests-2",
                        CheckStatus.COMPLETED,
                        CheckConclusion.FAILURE,
                        run_id=801,
                        workflow="Lint & Unit",
                        attempt=1,
                    ),
                ]
            }
        )
        h.forge.put_pr(pr_more)
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=301,
                sha=pr_more.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1

        # Rerun (attempt 2) of the same failing run at the same commit does NOT spam
        # a duplicate DM.
        pr_rerun = pr.model_copy(
            update={
                "checks": [
                    _check(
                        303,
                        "unit-tests",
                        CheckStatus.COMPLETED,
                        CheckConclusion.FAILURE,
                        run_id=801,
                        workflow="Lint & Unit",
                        attempt=2,
                    )
                ]
            }
        )
        h.forge.put_pr(pr_rerun)
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=301,
                sha=pr_rerun.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1

        # A new commit with a diagnosed pr_caused failure DOES alert using CiObservation!
        new_sha = "d" * 40
        await h.service.store.add_ci_observation(
            CiObservation(
                repo=REPO,
                number=301,
                sha=new_sha,
                run_id=805,
                check_id=305,
                check_name="unit-tests",
                workflow="Lint & Unit",
                category="pr_caused",
                root_cause=RootCause(
                    jobs=["unit-tests"],
                    failing="test_step",
                    origin="change",
                    cause="missing squeeze on batch dim",
                ),
            )
        )
        pr_new_commit = pr.model_copy(
            update={
                "head_sha": new_sha,
                "checks": [
                    _check(
                        305,
                        "unit-tests",
                        CheckStatus.COMPLETED,
                        CheckConclusion.FAILURE,
                        run_id=805,
                        workflow="Lint & Unit",
                        attempt=1,
                    )
                ],
            }
        )
        h.forge.put_pr(pr_new_commit)
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=301,
                sha=pr_new_commit.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 2
        assert "[change] test_step: missing squeeze on batch dim" in _card_md(
            h.feishu.sent_user_cards[1][1]
        )

        # Once unscheduled and lint passes while run-ci is still absent (and PR is
        # approved/schedulable), NOW it sends the gated DM!
        await h.service.store.delete_arm(REPO, 301)
        pr_fixed = pr.model_copy(
            update={
                "head_sha": "c" * 40,
                "reviews": [
                    Review(
                        id=1,
                        author="maria",
                        state=ReviewEventState.APPROVED,
                        submitted_at=T0,
                    )
                ],
                "checks": [
                    _check(
                        304,
                        "unit-tests",
                        CheckStatus.COMPLETED,
                        CheckConclusion.SUCCESS,
                        run_id=802,
                        workflow="Lint & Unit",
                    )
                ],
            }
        )
        h.forge.put_pr(pr_fixed)
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=301,
                sha=pr_fixed.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 3
        assert h.feishu.sent_user_cards[2][1]["header"]["template"] == "turquoise"
    finally:
        await h.close()


async def test_ci_dm_alerts_toggle_standby_and_playbook_disable(tmp_path: Path) -> None:
    h = await Harness.create(
        tmp_path,
        layer={"labels": {"roles": {"ci_gate": "run-ci"}}},
    )
    try:
        await _bind_members(h)
        await h.service.store.set_state(
            "feishu_known_chats",
            [{"chat_id": "oc_team_group", "last_seen_at": T0.isoformat()}],
        )
        h.feishu.chat_members["oc_team_group"] = [
            {"open_id": "ou_maria", "name": "Maria"}
        ]
        # Toggle ci_dm_alerts off via the dispatch config API.
        async with _client(h, tmp_path, "maria") as c:
            res = await c.put(
                f"/api/repos/{REPO}/dispatch/digest-config",
                json={
                    "enabled": False,
                    "chat_id": "",
                    "cadence": "daily",
                    "alert_on_sla": False,
                    "dm_reminders": True,
                    "ci_dm_alerts": False,
                    "language": "en",
                    "reply_language": "auto",
                },
            )
            assert res.status_code == 200
            assert res.json()["digest_config"]["ci_dm_alerts"] is False

        pr = make_pr(
            number=401,
            labels=["run-ci"],
            checks=[
                _check(
                    401,
                    "unit",
                    CheckStatus.COMPLETED,
                    CheckConclusion.FAILURE,
                    run_id=901,
                )
            ],
        )
        h.forge.put_pr(pr)
        await h.service.store.save_arm(
            MergeArm(
                repo=REPO,
                number=401,
                sha=pr.head_sha,
                armed_by="maria",
                armed_at=T0,
                armer_permission=Permission.ADMIN,
            )
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=401,
                sha=pr.head_sha,
            )
        )
        await h.settle()
        assert h.feishu.sent_user_cards == []
        assert await h.service.store.list_jobs(playbooks=["ci_notify"], repo=REPO) == []

        # Re-enable ci_dm_alerts (in English) -> next event alerts in English.
        async with _client(h, tmp_path, "maria") as c:
            res = await c.put(
                f"/api/repos/{REPO}/dispatch/digest-config",
                json={
                    "enabled": False,
                    "chat_id": "",
                    "cadence": "daily",
                    "alert_on_sla": False,
                    "dm_reminders": True,
                    "ci_dm_alerts": True,
                    "language": "en",
                    "reply_language": "auto",
                },
            )
            assert res.status_code == 200
            assert res.json()["digest_config"]["ci_dm_alerts"] is True

        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=401,
                sha=pr.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1
        assert (
            "CI Failure Alert"
            in h.feishu.sent_user_cards[0][1]["header"]["title"]["content"]
        )
    finally:
        await h.close()

    # Standby host never sends proactive CI DMs.
    h_standby = await Harness.create(
        tmp_path / "standby",
        layer={"labels": {"roles": {"ci_gate": "run-ci"}}},
        standby=True,
    )
    try:
        await _bind_members(h_standby)
        pr = make_pr(number=402, labels=[])
        h_standby.forge.put_pr(pr)
        await h_standby.service.bus.publish(
            Event(kind=EventKind.PR_OPENED, repo=REPO, number=402, sha=pr.head_sha)
        )
        await h_standby.settle()
        assert h_standby.feishu.sent_user_cards == []
        assert (
            await h_standby.service.store.list_jobs(playbooks=["ci_notify"], repo=REPO)
            == []
        )
    finally:
        await h_standby.close()


async def test_schedulable_and_scheduled_ci_alerts_also_post_to_feishu_group(
    tmp_path: Path,
) -> None:
    """Schedulable PR alerts (`gated`), scheduled CI failures (`failed`), and
    scheduled merge problems (`merge.failed`) are sent to the Feishu group chat
    in addition to maintainer DMs."""
    from auto_maintainer.domain.actions import ActionKind, NotifyPayload, make_action
    from auto_maintainer.domain.records import ActionRecord, ActionStatus

    h = await Harness.create(
        tmp_path,
        layer={"labels": {"roles": {"ci_gate": "run-ci"}}},
    )
    try:
        await _bind_members(h)
        h.service.settings.base_url = "https://am.example.com"
        h.service.info.base_url = "https://am.example.com"
        await h.service.store.set_state(
            "feishu_known_chats",
            [{"chat_id": "oc_team_group", "last_seen_at": T0.isoformat()}],
        )

        # 1. Schedulable PR ready for run-ci -> sent to BOTH DM and Feishu group!
        pr_ready = make_pr(
            number=501,
            author="alice",
            labels=[],
            reviews=[
                Review(
                    id=1,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
            mergeable=Mergeable.MERGEABLE,
            checks=[
                CheckRun(
                    id=10,
                    name="ci-test-finish",
                    status="completed",
                    conclusion="success",
                )
            ],
        )
        h.forge.put_pr(pr_ready)
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=501,
                sha=pr_ready.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_cards) == 1
        assert h.feishu.sent_cards[0][0] == "oc_team_group"
        assert (
            "可调度 CI 提醒" in h.feishu.sent_cards[0][1]["header"]["title"]["content"]
        )
        assert "https://am.example.com/pr/acme/widget/501" in _card_md(
            h.feishu.sent_cards[0][1]
        )

        # 2. Raw un-diagnosed scheduled PR CI failure -> DM only, NOT posted to
        # the Feishu group (group waits for diagnosed, non-flaky `merge.failed`
        # so flaky failures, retries, and double-posts do not flood the group).
        pr_fail = make_pr(
            number=502,
            author="alice",
            labels=["run-ci"],
            checks=[
                CheckRun(
                    id=20,
                    run_id=9001,
                    name="pytest",
                    workflow="Unit Tests",
                    status="completed",
                    conclusion="failure",
                    summary="AssertionError: expected 1 == 2",
                )
            ],
        )
        h.forge.put_pr(pr_fail)
        await h.service.store.save_arm(
            MergeArm(
                repo=REPO,
                number=502,
                sha=pr_fail.head_sha,
                armed_by="maria",
                armed_at=T0,
                armer_permission=Permission.ADMIN,
                auto=True,
            )
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=502,
                sha=pr_fail.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_cards) == 1
        assert any(
            "CI 失败提醒" in c["header"]["title"]["content"]
            for _, c in h.feishu.sent_user_cards
        )

        # 3. Flaky / infra / rerun merge.failed -> skipped for Feishu group!
        await h.service.store.save_snapshot(pr_fail)
        await h.service.store.add_ci_observation(
            CiObservation(
                repo=REPO,
                number=502,
                sha=pr_fail.head_sha,
                run_id=9001,
                check_id=20,
                check_name="pytest",
                workflow="Unit Tests",
                category="flaky",
                explanation="Transient network timeout downloading wheel",
            )
        )
        act_flaky = make_action(
            ActionKind.NOTIFY,
            REPO,
            NotifyPayload(
                event="merge.failed",
                text="acme/widget#502 (scheduled by maria): pytest failed — @maria, please fix or intervene",
            ),
            number=502,
            head_sha=pr_fail.head_sha,
            discriminator="merge.failed:flaky",
        )
        await h.service.store.add_action(
            ActionRecord(action=act_flaky, status=ActionStatus.EXECUTED)
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.ACTION_EXECUTED,
                repo=REPO,
                number=502,
                payload={"action_id": act_flaky.id, "kind": str(ActionKind.NOTIFY)},
            )
        )
        await h.settle()
        assert len(h.feishu.sent_cards) == 1  # Flaky failure NOT pushed to group!

        # 4. Real scheduled merge problem (merge conflict) -> sent to group & DM!
        act = make_action(
            ActionKind.NOTIFY,
            REPO,
            NotifyPayload(
                event="merge.failed",
                text="acme/widget#502 (scheduled by maria): merge conflict in foo.py — @maria, please fix or intervene",
            ),
            number=502,
            head_sha=pr_fail.head_sha,
            discriminator="merge.failed:conflict",
        )
        await h.service.store.add_action(
            ActionRecord(action=act, status=ActionStatus.EXECUTED)
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.ACTION_EXECUTED,
                repo=REPO,
                number=502,
                payload={"action_id": act.id, "kind": str(ActionKind.NOTIFY)},
            )
        )
        await h.settle()
        assert len(h.feishu.sent_cards) == 2
        cid, card = h.feishu.sent_cards[1]
        assert cid == "oc_team_group"
        assert "调度异常" in card["header"]["title"]["content"]
        md = _card_md(card)
        assert "https://am.example.com/pr/acme/widget/502" in md
        assert "<at id=ou_maria></at>" in md

        # 5. Another failure for the same PR within the 2h group cooldown -> NOT pushed to group again!
        act_again = make_action(
            ActionKind.NOTIFY,
            REPO,
            NotifyPayload(
                event="merge.failed",
                text="acme/widget#502 (scheduled by maria): unit-tests-cpu failed — @maria, please fix or intervene",
            ),
            number=502,
            head_sha="e" * 40,
            discriminator="merge.failed:cooldown",
        )
        await h.service.store.add_action(
            ActionRecord(action=act_again, status=ActionStatus.EXECUTED)
        )
        await h.service.bus.publish(
            Event(
                kind=EventKind.ACTION_EXECUTED,
                repo=REPO,
                number=502,
                payload={"action_id": act_again.id, "kind": str(ActionKind.NOTIFY)},
            )
        )
        await h.settle()
        assert len(h.feishu.sent_cards) == 2  # Cooldown suppresses repeated group spam!
    finally:
        await h.close()

    # Unconfigured Feishu app creates no ci_notify jobs.
    h_unconf = await Harness.create(
        tmp_path / "unconfigured",
        layer={"labels": {"roles": {"ci_gate": "run-ci"}}},
    )
    try:
        pr = make_pr(number=404, labels=[])
        h_unconf.forge.put_pr(pr)
        await h_unconf.service.bus.publish(
            Event(kind=EventKind.PR_OPENED, repo=REPO, number=404, sha=pr.head_sha)
        )
        await h_unconf.settle()
        assert h_unconf.feishu.sent_user_cards == []
        assert (
            await h_unconf.service.store.list_jobs(playbooks=["ci_notify"], repo=REPO)
            == []
        )
    finally:
        await h_unconf.close()

    # Profile playbooks.ci_notify.enabled: false disables it.
    h_off = await Harness.create(
        tmp_path / "off",
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
            "playbooks": {"ci_notify": {"enabled": False}},
        },
    )
    try:
        await _bind_members(h_off)
        pr = make_pr(number=403, labels=[])
        h_off.forge.put_pr(pr)
        await h_off.service.bus.publish(
            Event(kind=EventKind.PR_OPENED, repo=REPO, number=403, sha=pr.head_sha)
        )
        await h_off.settle()
        assert len(h_off.feishu.sent_user_cards) == 0
    finally:
        await h_off.close()


async def test_schedulable_notify_covers_no_gate_already_labeled_and_thread_resolve(
    tmp_path: Path,
) -> None:
    """PRs entering the Merge Schedule ready queue notify even when:
    1) the repo has no ci_gate label configured (e.g. RLinf-Hub),
    2) the PR already carries the ci_gate label (CI passed or awaiting fork approval),
    3) the repo's schedule.ready allows conflicts (no_conflict omitted), or
    4) the last blocking review thread is resolved via PR_UPDATED."""
    from auto_maintainer.domain.snapshot import ReviewThread

    # Case 1: repo with NO ci_gate label configured; approved PR with passing CI -> notifies once!
    h_nogate = await Harness.create(tmp_path / "nogate", layer={})
    try:
        await _bind_members(h_nogate)
        await h_nogate.service.store.set_state(
            "feishu_known_chats",
            [{"chat_id": "oc_hub_group", "last_seen_at": T0.isoformat()}],
        )
        pr_hub = make_pr(
            number=601,
            title="Add VLA-MOPD",
            labels=["enhancement"],
            reviews=[
                Review(
                    id=1,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
            checks=[
                _check(
                    1,
                    "commit-check",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=600,
                )
            ],
        )
        h_nogate.forge.put_pr(pr_hub)
        await h_nogate.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=601,
                sha=pr_hub.head_sha,
            )
        )
        await h_nogate.settle()
        assert [dest for dest, _ in h_nogate.feishu.sent_user_cards] == ["ou_maria"]
        assert [cid for cid, _ in h_nogate.feishu.sent_cards] == ["oc_hub_group"]
        title = h_nogate.feishu.sent_cards[0][1]["header"]["title"]["content"]
        assert "可调度" in title and "601" in title

        # Subsequent check event does not duplicate the schedulable alert.
        await h_nogate.service.bus.publish(
            Event(
                kind=EventKind.CHECKS_COMPLETED,
                repo=REPO,
                number=601,
                sha=pr_hub.head_sha,
            )
        )
        await h_nogate.settle()
        assert len(h_nogate.feishu.sent_user_cards) == 1
        assert len(h_nogate.feishu.sent_cards) == 1
    finally:
        await h_nogate.close()

    # Case 2 & 3 & 4: repo with ci_gate="run-ci" and schedule.ready omitting no_conflict.
    h_gate = await Harness.create(
        tmp_path / "gate",
        layer={
            "labels": {"roles": {"ci_gate": "run-ci"}},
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
        },
    )
    try:
        await _bind_members(h_gate)
        # 2a. Already has run-ci and CI passed, plus 1 unresolved thread -> NOT ready yet.
        pr_labeled = make_pr(
            number=602,
            title="Docs leaderboard update",
            labels=["run-ci"],
            mergeable=Mergeable.CONFLICTING,
            threads=[
                ReviewThread(id="th1", path="README.md", line=1, is_resolved=False)
            ],
            reviews=[
                Review(
                    id=2,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
            checks=[
                _check(
                    2,
                    "unit-tests",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=601,
                )
            ],
        )
        h_gate.forge.put_pr(pr_labeled)
        await h_gate.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=602,
                sha=pr_labeled.head_sha,
            )
        )
        await h_gate.settle()
        assert h_gate.feishu.sent_user_cards == []

        # 2b. Resolving the last thread emits PR_UPDATED -> enters schedulable queue -> notifies!
        pr_resolved = pr_labeled.model_copy(
            update={
                "threads": [
                    ReviewThread(id="th1", path="README.md", line=1, is_resolved=True)
                ]
            }
        )
        h_gate.forge.put_pr(pr_resolved)
        await h_gate.service.bus.publish(
            Event(
                kind=EventKind.PR_UPDATED,
                repo=REPO,
                number=602,
                sha=pr_resolved.head_sha,
                payload={"draft_changed": False, "threads_changed": True},
            )
        )
        await h_gate.settle()
        assert [dest for dest, _ in h_gate.feishu.sent_user_cards] == ["ou_maria"]
        assert (
            "602" in h_gate.feishu.sent_user_cards[0][1]["header"]["title"]["content"]
        )

        # 2c. Approved fork PR with run-ci and held workflow approval (unscheduled) -> notifies!
        pr_fork = make_pr(
            number=603,
            title="Fork fix",
            labels=["run-ci"],
            reviews=[
                Review(
                    id=3,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
            checks=[_held(3, 603, workflow="CI Test")],
        )
        h_gate.forge.put_pr(pr_fork)
        await h_gate.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=603,
                sha=pr_fork.head_sha,
            )
        )
        await h_gate.settle()
        assert len(h_gate.feishu.sent_user_cards) == 2
        assert (
            "603" in h_gate.feishu.sent_user_cards[1][1]["header"]["title"]["content"]
        )

        # 2d. PR_RECONCILED catches an already-approved unnotified PR, then skips
        # creating any job on subsequent reconciles (and skips unapproved PRs).
        pr_recon = make_pr(
            number=604,
            title="Already approved before restart",
            labels=["run-ci"],
            review_decision="APPROVED",
            reviews=[
                Review(
                    id=4,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
            checks=[
                _check(
                    4,
                    "unit-tests",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=604,
                )
            ],
        )
        pr_unapproved = make_pr(number=605, title="Unapproved PR", labels=[])
        h_gate.forge.put_pr(pr_recon)
        h_gate.forge.put_pr(pr_unapproved)
        await h_gate.service.store.save_snapshot(pr_recon)
        await h_gate.service.store.save_snapshot(pr_unapproved)

        for pr_item in (pr_recon, pr_unapproved):
            await h_gate.service.bus.publish(
                Event(
                    kind=EventKind.PR_RECONCILED,
                    repo=REPO,
                    number=pr_item.number,
                    sha=pr_item.head_sha,
                )
            )
        await h_gate.settle()
        assert len(h_gate.feishu.sent_user_cards) == 3
        assert (
            "604" in h_gate.feishu.sent_user_cards[2][1]["header"]["title"]["content"]
        )
        # Unapproved #605 created zero ci_notify jobs.
        jobs_605 = [
            j
            for j in await h_gate.service.store.list_jobs(
                playbooks=["ci_notify"], repo=REPO
            )
            if j.number == 605
        ]
        assert jobs_605 == []

        # Second reconcile for #604 creates NO new job and sends NO duplicate.
        before_jobs_604 = [
            j
            for j in await h_gate.service.store.list_jobs(
                playbooks=["ci_notify"], repo=REPO
            )
            if j.number == 604
        ]
        await h_gate.service.bus.publish(
            Event(
                kind=EventKind.PR_RECONCILED,
                repo=REPO,
                number=604,
                sha=pr_recon.head_sha,
            )
        )
        await h_gate.settle()
        after_jobs_604 = [
            j
            for j in await h_gate.service.store.list_jobs(
                playbooks=["ci_notify"], repo=REPO
            )
            if j.number == 604
        ]
        assert len(after_jobs_604) == len(before_jobs_604)
        assert len(h_gate.feishu.sent_user_cards) == 3
    finally:
        await h_gate.close()


def test_effective_ci_state_and_forge_blocked_rules() -> None:
    profile = RepoProfile(
        repo=REPO,
        ci=Ci(start=CiStart(optional_checks=["dco"])),
    )
    info = RepoInfo(name=REPO, required_checks=["Pre-commit", "simulator-ci"])
    pr = make_pr(
        number=701,
        checks=[
            _check(
                1,
                "Pre-commit",
                CheckStatus.COMPLETED,
                CheckConclusion.SUCCESS,
                run_id=701,
                workflow="Pre-commit",
            )
        ],
        merge_state="BLOCKED",
    )
    view = ci_view(pr, None, profile.ci.start)
    assert view.state == "passed"

    # Missing required check downgrades "passed" -> "none".
    gate_missing = GateResult(
        outcome="wait",
        items=[
            GateItem(name="check:Pre-commit", ok=True),
            GateItem(
                name="check:simulator-ci",
                ok=False,
                pending=True,
                detail="not reported yet",
            ),
        ],
    )
    assert effective_schedulable_ci_state(view, gate_missing) == "none"
    # While CI is not passed, BLOCKED is explained by pending CI (not suppressed).
    assert not is_blocked_by_forge_rules(pr, profile, info, "none")

    # Skipped/failed required workflow downgrades "passed" -> "failed".
    gate_skipped = GateResult(
        outcome="wait",
        items=[
            GateItem(
                name="workflow:Unit tests",
                ok=False,
                pending=True,
                detail="failed: every job was skipped",
            )
        ],
    )
    assert effective_schedulable_ci_state(view, gate_skipped) == "failed"

    # All required checks passed, yet GitHub still reports BLOCKED (and not behind):
    # suppress false "CI passed, ready to merge" notifications.
    gate_all_ok = GateResult(
        outcome="merge",
        items=[
            GateItem(name="check:Pre-commit", ok=True),
            GateItem(name="check:simulator-ci", ok=True),
        ],
    )
    assert effective_schedulable_ci_state(view, gate_all_ok) == "passed"
    assert is_blocked_by_forge_rules(pr, profile, info, "passed")

    # Behind base on a strict repo explains BLOCKED -> allow scheduling alert.
    pr_behind = pr.model_copy(update={"behind_base": True})
    info_strict = info.model_copy(update={"requires_up_to_date": True})
    assert not is_blocked_by_forge_rules(pr_behind, profile, info_strict, "passed")

    # DIRTY / DRAFT always suppressed.
    assert is_blocked_by_forge_rules(
        pr.model_copy(update={"merge_state": "DIRTY"}), profile, info, "none"
    )
    assert is_blocked_by_forge_rules(
        pr.model_copy(update={"merge_state": "DRAFT"}), profile, info, "none"
    )

    # Recent approval settle window applies only when CI already passed.
    now = datetime(2026, 6, 10, 9, 0, 20, tzinfo=UTC)
    pr_recent = pr.model_copy(
        update={
            "reviews": [
                Review(
                    id=1,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=datetime(2026, 6, 10, 9, 0, 5, tzinfo=UTC),
                )
            ]
        }
    )
    assert approval_settle_delay(pr_recent, now, effective_ci_state="passed") == 45
    assert approval_settle_delay(pr_recent, now, effective_ci_state="running") is None
    assert (
        approval_settle_delay(
            pr_recent,
            datetime(2026, 6, 10, 9, 1, 10, tzinfo=UTC),
            effective_ci_state="passed",
        )
        is None
    )


async def test_ci_notify_downgrades_missing_required_check_and_suppresses_blocked(
    tmp_path: Path,
) -> None:
    """PRs with missing required status checks never claim CI passed, and PRs
    blocked by GitHub ruleset rules (merge_state=BLOCKED while checks passed)
    do not trigger ready-to-merge alerts until the block clears."""
    h = await Harness.create(tmp_path)
    try:
        await _bind_members(h)
        h.forge.add_repo(
            h.forge.repos[REPO].model_copy(
                update={"required_checks": ["Pre-commit", "simulator-ci"]}
            )
        )

        # 1. Pre-commit passed, simulator-ci not reported yet -> card must NOT claim
        # "当前 CI 已通过" / "可调度合并提醒".
        pr_missing_req = make_pr(
            number=710,
            title="RPent partial check",
            reviews=[
                Review(
                    id=1,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
            checks=[
                _check(
                    710,
                    "Pre-commit",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=710,
                    workflow="Pre-commit",
                )
            ],
        )
        h.forge.put_pr(pr_missing_req)
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=710,
                sha=pr_missing_req.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1
        card_710 = h.feishu.sent_user_cards[0][1]
        assert "可调度 CI 提醒" in card_710["header"]["title"]["content"]
        assert "当前 CI 已通过" not in _card_md(card_710)

        # 2. Both required checks pass, but GitHub still reports merge_state=BLOCKED ->
        # suppressed until merge_state clears to CLEAN.
        pr_blocked = make_pr(
            number=711,
            title="Blocked by ruleset",
            merge_state="BLOCKED",
            reviews=[
                Review(
                    id=2,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
            checks=[
                _check(
                    711,
                    "Pre-commit",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=711,
                    workflow="Pre-commit",
                ),
                _check(
                    712,
                    "simulator-ci",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=712,
                    workflow="Simulator CI",
                ),
            ],
        )
        h.forge.put_pr(pr_blocked)
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=711,
                sha=pr_blocked.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1

        # Once GitHub clears BLOCKED -> CLEAN, ready-to-merge alert fires.
        h.forge.put_pr(pr_blocked.model_copy(update={"merge_state": "CLEAN"}))
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_UPDATED,
                repo=REPO,
                number=711,
                sha=pr_blocked.head_sha,
            )
        )
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 2
        card_711 = h.feishu.sent_user_cards[1][1]
        assert "可调度合并提醒" in card_711["header"]["title"]["content"]
        assert "当前 CI 已通过" in _card_md(card_711)
    finally:
        await h.close()


async def test_ci_notify_defers_recent_approval_and_skips_if_merged(
    tmp_path: Path,
) -> None:
    """A freshly approved green PR waits out the settle window so a reviewer who
    immediately merges on GitHub never receives a post-merge notification; one
    that stays open notifies once the settle window elapses."""
    h = await Harness.create(tmp_path)
    try:
        await _bind_members(h)
        recent = h.clock.now() - timedelta(seconds=10)

        # Case A: Reviewer approves and merges 15 seconds later -> zero alert.
        pr_fast_merge = make_pr(
            number=720,
            title="Quick approve and merge",
            reviews=[
                Review(
                    id=1,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=recent,
                )
            ],
            checks=[
                _check(
                    720,
                    "commit-check",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=720,
                )
            ],
        )
        h.forge.put_pr(pr_fast_merge)
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=720,
                sha=pr_fast_merge.head_sha,
            )
        )
        await h.settle()
        assert h.feishu.sent_user_cards == []
        jobs = [
            j
            for j in await h.service.store.list_jobs(playbooks=["ci_notify"], repo=REPO)
            if j.number == 720
        ]
        assert len(jobs) == 1
        assert jobs[0].status == JobStatus.QUEUED
        assert jobs[0].not_before is not None

        # PR merges before the settle window expires.
        h.forge.put_pr(pr_fast_merge.model_copy(update={"state": PrState.MERGED}))
        h.clock.advance(seconds=60)
        await h.settle()
        assert h.feishu.sent_user_cards == []

        # Case B: Another freshly approved green PR stays open -> alerts after window.
        recent2 = h.clock.now() - timedelta(seconds=5)
        pr_stays_open = make_pr(
            number=721,
            title="Approved waiting for merge queue",
            reviews=[
                Review(
                    id=2,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=recent2,
                )
            ],
            checks=[
                _check(
                    721,
                    "commit-check",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=721,
                )
            ],
        )
        h.forge.put_pr(pr_stays_open)
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=721,
                sha=pr_stays_open.head_sha,
            )
        )
        await h.settle()
        assert h.feishu.sent_user_cards == []

        h.clock.advance(seconds=60)
        await h.settle()
        assert len(h.feishu.sent_user_cards) == 1
        assert "721" in h.feishu.sent_user_cards[0][1]["header"]["title"]["content"]
    finally:
        await h.close()


async def test_ci_notify_pre_send_recheck_aborts_when_pr_merges_mid_flight(
    tmp_path: Path,
) -> None:
    """If a PR merges between initial evaluation and the final send, the fresh
    pre-send re-check aborts delivery cleanly."""
    h = await Harness.create(tmp_path)
    try:
        await _bind_members(h)
        pr_open = make_pr(
            number=730,
            title="Merged during gate evaluation",
            reviews=[
                Review(
                    id=1,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
            checks=[
                _check(
                    730,
                    "commit-check",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=730,
                )
            ],
        )
        h.forge.put_pr(pr_open)

        orig_get_pr = h.forge.get_pr
        calls = 0

        async def _racing_get_pr(repo: str, number: int):
            nonlocal calls
            res = await orig_get_pr(repo, number)
            if number == 730:
                calls += 1
                if calls >= 2 and res is not None:
                    return res.model_copy(update={"state": PrState.MERGED})
            return res

        h.forge.get_pr = _racing_get_pr  # type: ignore[method-assign]

        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=730,
                sha=pr_open.head_sha,
            )
        )
        await h.settle()
        assert calls >= 2
        assert h.feishu.sent_user_cards == []
    finally:
        await h.close()


async def test_ci_group_alerts_persists_and_partial_digest_config_preserves_fields(
    tmp_path: Path,
) -> None:
    """Disabling ci_group_alerts via PUT /dispatch/digest-config persists and
    mutes group cards while still allowing maintainer DMs; partial updates
    preserve unset fields."""
    h = await Harness.create(tmp_path)
    try:
        await _bind_members(h)
        await h.service.store.set_state(
            "feishu_known_chats",
            [{"chat_id": "oc_team_group", "last_seen_at": T0.isoformat()}],
        )
        h.feishu.chat_members["oc_team_group"] = [
            {"open_id": "ou_maria", "name": "Maria"}
        ]

        # Partial update disables only ci_group_alerts while preserving defaults.
        async with _client(h, tmp_path, "maria") as c:
            res = await c.put(
                f"/api/repos/{REPO}/dispatch/digest-config",
                json={"ci_group_alerts": False},
            )
            assert res.status_code == 200, res.text
            dcfg = res.json()["digest_config"]
            assert dcfg["ci_dm_alerts"] is True
            assert dcfg["ci_group_alerts"] is False

        pr = make_pr(
            number=740,
            title="DM only alert",
            reviews=[
                Review(
                    id=1,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=T0,
                )
            ],
            checks=[
                _check(
                    740,
                    "commit-check",
                    CheckStatus.COMPLETED,
                    CheckConclusion.SUCCESS,
                    run_id=740,
                )
            ],
        )
        h.forge.put_pr(pr)
        await h.service.bus.publish(
            Event(
                kind=EventKind.PR_REVIEW_SUBMITTED,
                repo=REPO,
                number=740,
                sha=pr.head_sha,
            )
        )
        await h.settle()
        assert [dest for dest, _ in h.feishu.sent_user_cards] == ["ou_maria"]
        assert h.feishu.sent_cards == []

        # Partial update disables ci_dm_alerts while preserving ci_group_alerts=False.
        async with _client(h, tmp_path, "maria") as c:
            res2 = await c.put(
                f"/api/repos/{REPO}/dispatch/digest-config",
                json={"ci_dm_alerts": False},
            )
            assert res2.status_code == 200, res2.text
            dcfg2 = res2.json()["digest_config"]
            assert dcfg2["ci_dm_alerts"] is False
            assert dcfg2["ci_group_alerts"] is False
    finally:
        await h.close()
