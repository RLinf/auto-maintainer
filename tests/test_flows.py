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

"""End-to-end flows on fakes (design section 6)."""

from __future__ import annotations

from pathlib import Path

from auto_maintainer.domain.actions import ActionKind, ActionStatus, ProposalState
from auto_maintainer.domain.agents import AgentTask
from auto_maintainer.domain.events import EventKind
from auto_maintainer.domain.markers import parse_markers
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.snapshot import (
    CheckConclusion,
    CheckRun,
    CheckStatus,
    Commit,
    Mergeable,
    PrFile,
    Review,
    ReviewEventState,
)
from auto_maintainer.playbooks.requests import SETTLE_SECONDS
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness

LABELS = {
    "needs_review": "needs review",
    "changes_requested": "waiting on author",
    "ci_gate": "run-ci",
    "community": "community",
}

REVIEW = {
    "summary": "Guards against empty batches in the loader.",
    "findings": [
        {
            "id": "F1",
            "severity": "major",
            "category": "correctness",
            "title": "Off-by-one in the batch loop",
            "body": "The loop skips the last batch when the size divides evenly.",
            "path": "src/loader.py",
            "line": 12,
            "suggestion": "for i in range(n + 1):",
        }
    ],
    "recommendation": "Changes requested",
}


def _signed(msg: str) -> str:
    return f"{msg}\n\nSigned-off-by: Alice <alice@example.com>"


def _pr(**kw):
    defaults = {
        "files": [PrFile(path="src/loader.py", additions=20, deletions=2)],
        "commits": [
            Commit(sha="c" * 40, message=_signed("fix(core): handle empty batches"))
        ],
    }
    defaults.update(kw)
    return make_pr(**defaults)


async def _ask_ci(h: Harness, number: int = 42, by: str = "maria") -> None:
    """A person presses Explain failures on the PR page: the CI doctor runs only
    when someone asks."""
    from auto_maintainer.domain.events import Event

    await h.emit(
        Event(
            kind=EventKind.DASHBOARD_COMMAND,
            repo="acme/widget",
            number=number,
            payload={"command": "ci_diagnose", "by": by},
        )
    )
    await h.settle()


async def _auto(h: Harness, **levels: str) -> None:
    from auto_maintainer.domain.memory import profile_path
    from auto_maintainer.profiles.layers import dump_yaml, parse_yaml

    path = profile_path("acme/widget")
    layer = parse_yaml(h.memory.files[path], path)
    layer.setdefault("policy", {}).update(
        {k.replace("_", ".", 1): {"level": v} for k, v in levels.items()}
    )
    layer.setdefault("labels", {})["roles"] = LABELS
    h.memory.files[path] = dump_yaml(layer)
    await h.approve_directly("acme/widget", "maria")


async def test_new_pr_in_shadow_writes_nothing(harness: Harness) -> None:
    harness.forge.put_pr(_pr())
    harness.runner.queue(
        "triage", {"summary": "Fixes empty batches.", "labels": ["bug"]}
    )
    harness.runner.queue(
        "evaluate",
        {
            "scores": {"impact": 6, "urgency": 7, "strategic": 5, "readiness": 8},
            "summary": "s",
            "rationale": "r",
        },
    )
    harness.runner.queue("review", REVIEW)
    harness.runner.queue("verify", {"verdicts": [{"id": "F1", "confirmed": True}]})
    events = await harness.poll()
    assert [e.kind for e in events] == [EventKind.PR_OPENED]
    assert harness.forge.writes == [], "defaults keep every repository action in shadow"
    shadowed = await harness.store.list_actions(statuses=[ActionStatus.SHADOWED])
    kinds = {r.action.kind for r in shadowed}
    assert {"label.apply", "review.post"} <= {str(k) for k in kinds}
    evaluation = await harness.store.get_evaluation("acme/widget", 42)
    assert (
        evaluation is not None
        and evaluation.tier in {"P0", "P1", "P2", "P3"}
        and evaluation.total > 0
    )


async def test_review_is_proposed_then_posted_with_marker_and_footer(
    harness: Harness,
) -> None:
    await _auto(harness, label_apply="auto", review_post="propose")
    harness.forge.put_pr(_pr())
    harness.runner.queue(
        "triage", {"summary": "Fixes empty batches.", "labels": ["bug"]}
    )
    harness.runner.queue("review", REVIEW)
    harness.runner.queue("verify", {"verdicts": [{"id": "F1", "confirmed": True}]})
    harness.runner.on(
        "evaluate",
        lambda t: {
            "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
            "summary": "s",
            "rationale": "r",
        },
    )
    await harness.poll()

    labels = harness.forge.writes_of("add_labels")
    assert labels and set(labels[0]["labels"]) >= {"bug", "needs review", "community"}
    assert not harness.forge.writes_of("create_review")
    proposals = await harness.store.list_proposals(ProposalState.PENDING)
    review = [
        p
        for p in proposals
        if (await harness.store.get_action(p.action_id)).action.kind == "review.post"
    ]
    assert len(review) == 1

    await harness.service.pipeline.approve(review[0].id, "maria")
    await harness.settle()
    posted = harness.forge.writes_of("create_review")
    assert len(posted) == 1
    body = posted[0]["body"]
    markers = parse_markers(body)
    assert markers and markers[0].kind == "review" and markers[0].sha == "a" * 40
    assert "approved by maria" in body and "@maria" not in body
    assert posted[0]["comments"][0]["path"] == "src/loader.py"
    assert "```suggestion" in posted[0]["comments"][0]["body"]
    # the changes_requested role follows a "Changes requested" recommendation
    assert any(
        "waiting on author" in w["labels"]
        for w in harness.forge.writes_of("add_labels")
    )


async def test_followup_after_new_commits(harness: Harness) -> None:
    await _auto(harness, review_post="auto", thread_reply="auto", label_apply="auto")
    harness.forge.put_pr(_pr())
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.on(
        "evaluate",
        lambda t: {
            "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
            "summary": "s",
            "rationale": "r",
        },
    )
    harness.runner.queue("review", REVIEW)
    harness.runner.queue("verify", {"verdicts": [{"id": "F1", "confirmed": True}]})
    await harness.poll()
    assert len(harness.forge.writes_of("create_review")) == 1

    pr = await harness.forge.get_pr("acme/widget", 42)
    harness.forge.put_pr(pr.model_copy(update={"head_sha": "b" * 40}))
    harness.runner.queue(
        "followup",
        {
            "statuses": [
                {
                    "id": "F1",
                    "title": "Off-by-one",
                    "status": "resolved",
                    "fixed_in": "b" * 40,
                }
            ],
            "new_findings": [],
            "recommendation": "Ready",
        },
    )
    events = await harness.poll()
    assert EventKind.PR_SYNCHRONIZED in [e.kind for e in events]
    assert len(harness.forge.writes_of("create_review")) == 1, (
        "a push's review waits for more pushes"
    )
    harness.clock.advance(seconds=SETTLE_SECONDS + 1)
    await harness.settle()
    reviews = harness.forge.writes_of("create_review")
    assert len(reviews) == 2
    assert "All earlier review comments are resolved" in reviews[1]["body"]
    replies = harness.forge.writes_of("reply_to_review_comment")
    assert replies and "Resolved in `bbbbbbb`" in replies[0]["body"]
    reply_actions = await harness.store.list_actions(
        repo="acme/widget", number=42, kinds=[ActionKind.THREAD_REPLY]
    )
    assert len(reply_actions) == 1
    reply_payload = reply_actions[0].action.payload
    assert reply_payload["path"] == "src/loader.py"
    assert reply_payload["line"] == 12
    assert reply_payload["author"] == "auto-maintainer[bot]"
    assert "Off-by-one" in (reply_payload["excerpt"] or "")
    assert reply_payload["url"].endswith(f"#discussion_r{reply_payload['comment_id']}")


async def test_asked_about_flaky_ci_the_doctor_reruns_it(harness: Harness) -> None:
    await _auto(harness, ci_rerun_failed="auto")
    check = CheckRun(
        id=7,
        name="unit",
        workflow="CI",
        status=CheckStatus.COMPLETED,
        conclusion=CheckConclusion.FAILURE,
        run_id=99,
        run_attempt=1,
    )
    harness.forge.put_pr(
        _pr(
            checks=[
                check.model_copy(
                    update={"status": CheckStatus.IN_PROGRESS, "conclusion": None}
                )
            ]
        )
    )
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.on(
        "evaluate",
        lambda t: {
            "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
            "summary": "s",
            "rationale": "r",
        },
    )
    harness.runner.on("review", lambda t: REVIEW)
    harness.runner.on("verify", lambda t: {"verdicts": []})
    await harness.poll()
    harness.forge.job_logs[7] = "step 3\nnpm ERR! network ECONNRESET while fetching\n"
    pr = await harness.forge.get_pr("acme/widget", 42)
    harness.forge.put_pr(pr.model_copy(update={"checks": [check]}))
    events = await harness.poll()
    assert EventKind.CHECKS_COMPLETED in [e.kind for e in events]
    assert harness.forge.writes_of("rerun_failed_jobs") == [], "nobody asked yet"
    await _ask_ci(harness)
    assert harness.forge.writes_of("rerun_failed_jobs") == [
        {"repo": "acme/widget", "run_id": 99}
    ]
    observations = await harness.store.list_ci_observations("acme/widget")
    assert (
        observations[-1].signature == "gha-network-reset"
        and observations[-1].category == "flaky"
    )


async def test_a_standby_host_reruns_only_what_a_person_approves(
    tmp_path: Path,
) -> None:
    from auto_maintainer.domain.actions import ActionKind, RerunPayload, make_action

    h = await Harness.create(
        tmp_path,
        layer={"extends": ["github-actions"], "review": {"trigger": "events"}},
        standby=True,
    )
    try:
        await _auto(h, ci_rerun_failed="auto")
        check = CheckRun(
            id=7,
            name="unit",
            workflow="CI",
            status=CheckStatus.COMPLETED,
            conclusion=CheckConclusion.FAILURE,
            run_id=99,
            run_attempt=1,
        )
        running = check.model_copy(
            update={"status": CheckStatus.IN_PROGRESS, "conclusion": None}
        )
        h.forge.put_pr(_pr(checks=[running]))
        h.runner.on("triage", lambda t: {"summary": "s", "labels": []})
        h.runner.on(
            "evaluate",
            lambda t: {
                "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
                "summary": "s",
                "rationale": "r",
            },
        )
        h.runner.on("review", lambda t: REVIEW)
        h.runner.on("verify", lambda t: {"verdicts": []})
        await h.poll()
        h.forge.job_logs[7] = "step 3\nnpm ERR! network ECONNRESET while fetching\n"
        pr = await h.forge.get_pr("acme/widget", 42)
        h.forge.put_pr(pr.model_copy(update={"checks": [check]}))
        await h.poll()
        await _ask_ci(h)
        assert h.forge.writes_of("rerun_failed_jobs") == [], "the other host reruns it"
        [shadowed] = await h.store.list_actions(
            repo="acme/widget", kinds=[ActionKind.CI_RERUN_FAILED]
        )
        assert shadowed.status == ActionStatus.SHADOWED
        assert shadowed.decision.rule == "standby records ci.rerun_failed"

        pressed = make_action(
            ActionKind.CI_RERUN_FAILED,
            "acme/widget",
            RerunPayload(run_id=99, workflow="CI", attempt=1),
            number=42,
            head_sha=pr.head_sha,
            discriminator="run-ci:99:1",
            draft_for="maria",
        )
        record = await h.service.pipeline.submit(pressed)
        assert record.status == ActionStatus.PROPOSED
        proposal = await h.store.proposal_for_action(pressed.id)
        await h.service.pipeline.approve(proposal.id, "maria")
        await h.settle()
        assert h.forge.writes_of("rerun_failed_jobs") == [
            {"repo": "acme/widget", "run_id": 99}
        ]
    finally:
        await h.close()


async def _failing_ci(harness: Harness, log: str) -> None:
    """Bring PR 42 through its first poll, then fail its ``unit`` job with ``log``."""
    check = CheckRun(
        id=8,
        name="unit",
        workflow="CI",
        status=CheckStatus.COMPLETED,
        conclusion=CheckConclusion.FAILURE,
        run_id=100,
        run_attempt=1,
    )
    harness.forge.put_pr(
        _pr(
            checks=[
                check.model_copy(
                    update={"status": CheckStatus.IN_PROGRESS, "conclusion": None}
                )
            ]
        )
    )
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.on(
        "evaluate",
        lambda t: {
            "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
            "summary": "s",
            "rationale": "r",
        },
    )
    harness.runner.on("review", lambda t: REVIEW)
    harness.runner.on("verify", lambda t: {"verdicts": []})
    await harness.poll()
    harness.forge.job_logs[8] = log
    pr = await harness.forge.get_pr("acme/widget", 42)
    harness.forge.put_pr(pr.model_copy(update={"checks": [check]}))
    await harness.poll()
    assert _ci_kinds(harness) == [], "a failed check alone costs no agent"
    await _ask_ci(harness)


async def test_a_real_ci_failure_gets_its_root_cause_from_the_code(
    harness: Harness,
) -> None:
    await _auto(harness, comment_upsert="auto")
    looks: list[AgentTask] = []

    def diagnose(task: AgentTask) -> dict:
        looks.append(task)
        return {
            "category": "pr_caused",
            "confidence": 0.6,
            "explanation": "test_empty_batch fails",
        }

    harness.runner.on("ci_diagnose", diagnose)
    asked: list[str] = []

    def root_cause(task):
        asked.append(task.prompt)
        assert task.mode == "read_only"
        assert "never other runs" in task.prompt
        return {
            "causes": [
                {
                    "jobs": ["unit", "lint"],
                    "failing": "tests/test_loader.py::test_empty_batch",
                    "origin": "change",
                    "cause": "The new guard returns None for an empty batch, and the "
                    "caller iterates over the result.",
                    "culprits": [
                        {"path": "src/loader.py", "line": 12, "why": "returns None"},
                        {"path": "../../etc/passwd", "line": 1, "why": "outside"},
                    ],
                    "fix": "Return an empty list instead of None.",
                    "evidence": ["TypeError: 'NoneType' object is not iterable"],
                    "confidence": 0.8,
                }
            ]
        }

    harness.runner.on("ci_root_cause", root_cause)
    await _failing_ci(
        harness,
        "FAILED tests/test_loader.py::test_empty_batch\n"
        "TypeError: 'NoneType' object is not iterable\n",
    )
    assert asked and "test_empty_batch" in asked[0]
    [look] = looks
    assert look.budget == "quick", "a first look is capped like other quick checks"
    assert "do not run commands, read files, or fetch logs" in look.prompt
    [observation] = [
        o
        for o in await harness.store.list_ci_observations("acme/widget")
        if o.check_id == 8
    ]
    cause = observation.root_cause
    assert cause is not None and cause.jobs == ["unit"]  # lint did not fail here
    assert [c.path for c in cause.culprits] == ["src/loader.py"]
    [comment] = [
        w
        for w in harness.forge.writes_of("create_comment")
        if "CI failures" in w["body"]
    ]
    body = comment["body"]
    assert "tests/test_loader.py::test_empty_batch" in body
    assert "`src/loader.py:12`: returns None" in body
    assert "Suggested fix: Return an empty list instead of None." in body
    assert "0.8" not in body and "passwd" not in body


async def test_a_failure_the_change_did_not_cause_goes_to_the_maintainers(
    harness: Harness,
) -> None:
    await _auto(harness, comment_upsert="auto", notify="auto")
    harness.runner.on(
        "ci_diagnose",
        lambda t: {"category": "unknown", "confidence": 0.2, "explanation": "?"},
    )
    harness.runner.on(
        "ci_root_cause",
        lambda t: {
            "causes": [
                {
                    "jobs": ["unit"],
                    "failing": "tests/test_clock.py::test_tz",
                    "origin": "base",
                    "cause": "The test assumes the runner's time zone is UTC.",
                    "confidence": 0.7,
                }
            ]
        },
    )
    await _failing_ci(harness, "FAILED tests/test_clock.py::test_tz\n")
    [comment] = [
        w
        for w in harness.forge.writes_of("create_comment")
        if "CI failures" in w["body"]
    ]
    assert "does not come from this PR" in comment["body"]
    notes = [
        a
        for a in await harness.store.list_actions(repo="acme/widget")
        if a.action.kind == "notify"
    ]
    assert any(n.action.payload["event"] == "ci.base" for n in notes)


async def test_without_a_root_cause_the_first_look_still_explains(
    harness: Harness,
) -> None:
    await _auto(harness, comment_upsert="auto")
    harness.runner.on(
        "ci_diagnose",
        lambda t: {
            "category": "pr_caused",
            "confidence": 0.6,
            "explanation": "test_empty_batch fails on the new guard",
        },
    )
    harness.runner.on("ci_root_cause", lambda t: {"causes": []})
    await _failing_ci(harness, "FAILED tests/test_loader.py::test_empty_batch\n")
    [comment] = [
        w
        for w in harness.forge.writes_of("create_comment")
        if "CI failures" in w["body"]
    ]
    assert "**unit**: test_empty_batch fails on the new guard" in comment["body"]


def _ci_kinds(harness: Harness) -> list[str]:
    return [
        str(t.kind)
        for t in harness.runner.tasks
        if str(t.kind) in ("ci_diagnose", "ci_root_cause")
    ]


async def test_the_same_failure_at_the_same_head_is_not_diagnosed_again(
    harness: Harness,
) -> None:
    await _auto(harness, comment_upsert="auto")
    harness.runner.on(
        "ci_diagnose",
        lambda t: {
            "category": "pr_caused",
            "confidence": 0.6,
            "explanation": "it fails",
        },
    )
    harness.runner.on(
        "ci_root_cause",
        lambda t: {
            "causes": [
                {
                    "jobs": ["unit"],
                    "failing": "tests/test_loader.py::test_empty_batch",
                    "origin": "change",
                    "cause": "The guard returns None.",
                    "confidence": 0.8,
                }
            ]
        },
    )
    log = (
        "2026-11-10T03:12:44.12Z FAILED tests/test_loader.py::test_empty_batch 0.31s\n"
    )
    await _failing_ci(harness, log)
    assert _ci_kinds(harness) == ["ci_diagnose", "ci_root_cause"]
    again = CheckRun(
        id=9,
        name="unit",
        workflow="CI",
        status=CheckStatus.COMPLETED,
        conclusion=CheckConclusion.FAILURE,
        run_id=100,
        run_attempt=2,
    )
    harness.forge.job_logs[9] = log.replace("03:12:44.12", "04:01:02.76").replace(
        "0.31", "0.29"
    )
    pr = await harness.forge.get_pr("acme/widget", 42)
    harness.forge.put_pr(pr.model_copy(update={"checks": [again]}))
    await harness.poll()
    await _ask_ci(harness)
    assert _ci_kinds(harness) == ["ci_diagnose", "ci_root_cause"], "nothing new to ask"
    [first, second] = [
        o
        for o in await harness.store.list_ci_observations("acme/widget")
        if o.check_name == "unit"
    ]
    assert second.fingerprint == first.fingerprint and second.check_id == 9
    assert second.root_cause == first.root_cause


async def test_a_runs_failed_jobs_get_one_first_look_and_the_runner_no_root_cause(
    harness: Harness,
) -> None:
    await _auto(harness, comment_upsert="auto", notify="auto")
    harness.runner.on(
        "ci_diagnose",
        lambda t: {
            "jobs": [
                {
                    "job": "unit",
                    "category": "infra",
                    "confidence": 0.9,
                    "explanation": "the docker daemon went away",
                },
                {
                    "job": "lint",
                    "category": "infra",
                    "confidence": 0.9,
                    "explanation": "the docker daemon went away",
                },
            ]
        },
    )
    harness.runner.on("ci_root_cause", lambda t: {"causes": []})
    jobs = [
        CheckRun(
            id=i,
            name=name,
            workflow="CI",
            status=CheckStatus.IN_PROGRESS,
            run_id=100,
            run_attempt=1,
        )
        for i, name in ((8, "unit"), (9, "lint"))
    ]
    harness.forge.put_pr(_pr(checks=jobs))
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.on(
        "evaluate",
        lambda t: {
            "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
            "summary": "s",
            "rationale": "r",
        },
    )
    harness.runner.on("review", lambda t: REVIEW)
    harness.runner.on("verify", lambda t: {"verdicts": []})
    await harness.poll()
    for job in jobs:
        harness.forge.job_logs[job.id] = "Error: the docker daemon returned EOF\n"
    failed = [
        j.model_copy(
            update={
                "status": CheckStatus.COMPLETED,
                "conclusion": CheckConclusion.FAILURE,
            }
        )
        for j in jobs
    ]
    pr = await harness.forge.get_pr("acme/widget", 42)
    harness.forge.put_pr(pr.model_copy(update={"checks": failed}))
    await harness.poll()
    await _ask_ci(harness)
    assert _ci_kinds(harness) == ["ci_diagnose"], "one look at both, no root cause"
    notes = [
        a.action.payload["event"]
        for a in await harness.store.list_actions(repo="acme/widget")
        if a.action.kind == "notify"
    ]
    assert notes.count("ci.infra") == 2


async def test_merge_waits_for_gate_then_merges_with_trailers(harness: Harness) -> None:
    from auto_maintainer.domain.memory import profile_path
    from auto_maintainer.profiles.layers import dump_yaml, parse_yaml

    path = profile_path("acme/widget")
    layer = parse_yaml(harness.memory.files[path], path)
    layer["merge"] = {"enabled": True}
    layer["ci"] = {"required_workflows": ["CI"]}
    layer["policy"] = {
        "pr.merge": {"level": "auto"},
        "comment.upsert": {"level": "auto"},
    }
    harness.memory.files[path] = dump_yaml(layer)
    await harness.approve_directly("acme/widget", "maria")
    harness.forge.set_permission("acme/widget", "bob", Permission.WRITE)
    running = CheckRun(id=8, name="unit", workflow="CI", status=CheckStatus.IN_PROGRESS)
    pr = _pr(
        title="fix(core): handle empty batches",
        checks=[running],
        # GitHub has worked out that it merges cleanly.
        mergeable=Mergeable.MERGEABLE,
        commits=[
            Commit(
                sha="c" * 40,
                message=_signed("fix(core): handle empty batches"),
                author_login="alice",
                author_name="Alice",
                author_email="alice@example.com",
            ),
            Commit(
                sha="e" * 40,
                message="test: cover it\n\nSigned-off-by: Alice <alice@example.com>\nCo-authored-by: Bo <bo@example.com>",
                author_login="carol",
                author_name="Carol",
                author_email="carol@example.com",
            ),
        ],
        reviews=[
            Review(
                id=1, author="bob", state=ReviewEventState.APPROVED, commit_sha="a" * 40
            )
        ],
    )
    harness.forge.put_pr(pr)
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.on(
        "evaluate",
        lambda t: {
            "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
            "summary": "s",
            "rationale": "r",
        },
    )
    harness.runner.on(
        "review", lambda t: {**REVIEW, "findings": [], "recommendation": "Ready"}
    )
    await harness.poll()

    from auto_maintainer.domain.events import Event

    harness.forge.put_pr(
        (await harness.forge.get_pr("acme/widget", 42)).model_copy(
            update={"comments": []}
        )
    )
    from auto_maintainer.domain.snapshot import IssueComment

    pr_now = await harness.forge.get_pr("acme/widget", 42)
    harness.forge.put_pr(
        pr_now.model_copy(
            update={"comments": [IssueComment(id=5, author="maria", body="/am merge")]}
        )
    )
    await harness.poll()
    assert await harness.store.get_arm("acme/widget", 42) is not None
    assert not harness.forge.writes_of("merge"), "CI is still running"

    done = running.model_copy(
        update={"status": CheckStatus.COMPLETED, "conclusion": CheckConclusion.SUCCESS}
    )
    pr_now = await harness.forge.get_pr("acme/widget", 42)
    harness.forge.put_pr(pr_now.model_copy(update={"checks": [done]}))
    await harness.poll()
    merges = harness.forge.writes_of("merge")
    assert len(merges) == 1
    assert merges[0]["subject"] == "fix(core): handle empty batches (#42)"
    assert merges[0]["body"] == (
        "Signed-off-by: Alice <alice@example.com>\n"
        "Co-authored-by: Bo <bo@example.com>\n"
        "Co-authored-by: Carol <carol@example.com>"
    )
    assert await harness.store.get_arm("acme/widget", 42) is None
    _ = Event


async def test_dev_mode_never_writes(tmp_path: Path) -> None:
    h = await Harness.create(
        tmp_path,
        layer={
            "policy": {"label.apply": {"level": "auto"}},
            "labels": {"roles": LABELS},
        },
        dev_mode=True,
    )
    try:
        h.forge.put_pr(_pr())
        h.runner.on("triage", lambda t: {"summary": "s", "labels": ["bug"]})
        h.runner.on(
            "evaluate",
            lambda t: {
                "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
                "summary": "s",
                "rationale": "r",
            },
        )
        h.runner.on("review", lambda t: REVIEW)
        h.runner.on("verify", lambda t: {"verdicts": []})
        await h.poll()
        assert h.forge.writes == []
    finally:
        await h.close()


async def test_agent_tasks_are_untrusted_unless_the_author_is_on_the_team(
    harness: Harness,
) -> None:
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.on(
        "evaluate",
        lambda t: {
            "scores": {"impact": 5, "urgency": 5, "strategic": 5, "readiness": 5},
            "summary": "s",
            "rationale": "r",
        },
    )
    harness.runner.on(
        "review", lambda t: {**REVIEW, "findings": [], "recommendation": "Ready"}
    )
    harness.forge.put_pr(_pr(number=50, author="outsider"))
    harness.forge.put_pr(_pr(number=51, sha="b" * 40, author="maria"))
    await harness.poll()
    by_pr = {
        t.prompt.split("review PR #")[1].split(" ")[0]: t.untrusted_input
        for t in harness.runner.tasks
        if t.kind == "review"
    }
    assert by_pr == {"50": True, "51": False}


async def test_a_maintainer_refreshes_and_scores_prs_again_on_request(
    harness: Harness, tmp_path: Path
) -> None:
    import httpx

    from auto_maintainer.domain.memory import repo_dir
    from auto_maintainer.web.app import create_app

    scores = iter([5, 9])
    prompts: list[str] = []

    def evaluate(task):
        prompts.append(task.prompt)
        value = next(scores)
        return {
            "scores": dict.fromkeys(
                ("impact", "urgency", "strategic", "readiness"), value
            ),
            "summary": f"scored {value}",
            "rationale": "r",
        }

    triage_prompts: list[str] = []

    def triage(task):
        triage_prompts.append(task.prompt)
        return {"summary": "s", "labels": []}

    harness.runner.on("evaluate", evaluate)
    harness.runner.on("triage", triage)
    harness.forge.put_pr(_pr())
    await harness.poll()
    first = await harness.store.get_evaluation("acme/widget", 42)
    assert first is not None and first.scores["impact"] == 5
    await harness.poll()
    assert len(prompts) == 1, "an unchanged PR is not scored again on its own"

    harness.memory.files[f"{repo_dir('acme/widget')}/knowledge/priority_lessons.md"] = (
        "# Priority lessons\n- Docs-only PRs are P3.\n"
    )
    harness.memory.files[f"{repo_dir('acme/widget')}/knowledge/review_lessons.md"] = (
        "# Review lessons\n- Keep review comments focused on blocking bugs.\n"
    )
    harness.forge.put_pr(_pr(title="fix(core): handle empty and short batches"))
    app = create_app(harness.service, data_dir=tmp_path, allow_dev_login=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as maria:
        await maria.get("/auth/dev?login=maria")
        maria.headers["x-am-csrf"] = maria.cookies.get("am_csrf") or ""
        refreshed = (await maria.post("/api/prs/acme/widget/42/refresh")).json()
        snapshot = await harness.store.get_snapshot("acme/widget", 42)
        assert snapshot is not None and snapshot.title.endswith("short batches")
        assert refreshed["changes"], "the title change is published"
        await harness.settle()
        prompts.clear()
        scores = iter([9])
        out = (
            await maria.post(
                "/api/evaluations",
                json={"prs": [{"repo": "acme/widget", "number": 42}]},
            )
        ).json()
        await harness.settle()
        polls = (await maria.post("/api/prs/refresh", json={})).json()
    assert out == [
        {
            "repo": "acme/widget",
            "number": 42,
            "run": "evaluate",
            "event": out[0]["event"],
        }
    ]
    assert len(prompts) == 1 and "Docs-only PRs are P3." in prompts[0]
    assert "Keep review comments focused on blocking bugs." not in prompts[0], (
        "review lessons stay out of priority evaluation prompts"
    )
    assert all(
        "Keep review comments focused on blocking bugs." not in p
        for p in triage_prompts
    ), "review lessons stay out of triage prompts"
    evaluated = [t for t in harness.runner.tasks if str(t.kind) == "evaluate"]
    assert all(Path(t.workdir).parts[-3:-1] == ("acme", "widget") for t in evaluated), (
        "each job works in its own repository's folder"
    )
    second = await harness.store.get_evaluation("acme/widget", 42)
    assert second is not None and second.scores["impact"] == 9
    assert polls["started"] + polls["running"] == ["acme/widget"]


async def test_a_rubric_with_new_dimensions_scores_each_pr_again_in_full(
    harness: Harness,
) -> None:
    from auto_maintainer.domain.events import Event
    from auto_maintainer.domain.memory import lock_path, profile_path, repo_dir
    from auto_maintainer.profiles.layers import dump_yaml, parse_yaml

    asked: list[str] = []

    def evaluate(task):
        asked.append(task.prompt)
        names = ("impact", "urgency", "strategic", "readiness", "safety")
        return {
            "scores": {n: 8 for n in names if f"- {n} (weight" in task.prompt},
            "summary": "s",
            "rationale": "r",
        }

    harness.runner.on("evaluate", evaluate)
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.forge.put_pr(_pr())
    await harness.poll()
    before = await harness.store.get_evaluation("acme/widget", 42)
    assert before is not None and before.total == 80.0

    path = profile_path("acme/widget")
    layer = parse_yaml(harness.memory.files[path], path)
    layer["priority"] = {"rubric": "rubric/rubric.yaml"}
    harness.memory.files[path] = dump_yaml(layer)
    harness.memory.files[f"{repo_dir('acme/widget')}/rubric/rubric.yaml"] = dump_yaml(
        {
            "dimensions": {
                "safety": {"weight": 0.5, "rule": "Protects the hardware."},
                "urgency": {"weight": 0.5, "rule": "Blocks a release."},
            }
        }
    )
    await harness.approve_directly("acme/widget", "maria")
    asked.clear()
    await harness.emit(
        Event(
            kind=EventKind.MEMORY_CHANGED,
            repo="acme/widget",
            payload={"sha": "m1", "paths": [lock_path("acme/widget")]},
        )
    )

    assert len(asked) == 1, "the PR is scored again instead of counting zeros"
    assert "- safety (weight" in asked[0] and "- urgency (weight" in asked[0], (
        "a score kept under a shared name is asked again too"
    )
    after = await harness.store.get_evaluation("acme/widget", 42)
    assert after is not None and after.scores == {"safety": 8.0, "urgency": 8.0}
    assert after.total == 80.0


async def test_the_chat_agent_scores_every_open_pr_again(
    harness: Harness, tmp_path: Path
) -> None:
    import httpx

    from auto_maintainer.web.app import create_app

    harness.forge.put_pr(_pr())
    harness.forge.put_pr(_pr(number=43, sha="d" * 40))
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.on(
        "evaluate",
        lambda t: {
            "scores": dict.fromkeys(("impact", "urgency", "strategic", "readiness"), 4),
            "summary": "s",
            "rationale": "r",
        },
    )
    await harness.poll()
    harness.runner.on(
        "chat",
        lambda t: {
            "reply": "Scoring again.",
            "proposals": [{"kind": "evaluate", "repo": "acme/widget"}],
        },
    )
    before = len([t for t in harness.runner.tasks if str(t.kind) == "evaluate"])
    app = create_app(harness.service, data_dir=tmp_path, allow_dev_login=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as maria:
        await maria.get("/auth/dev?login=maria")
        maria.headers["x-am-csrf"] = maria.cookies.get("am_csrf") or ""
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = (
            await maria.post(
                f"/api/chat/threads/{thread['id']}/messages",
                json={"text": "Score them again"},
            )
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        answer = (await maria.get(f"/api/chat/threads/{thread['id']}/messages")).json()[
            -1
        ]
        await harness.settle()
    assert "2 PR(s) in acme/widget" in answer["text"]
    after = len([t for t in harness.runner.tasks if str(t.kind) == "evaluate"])
    assert after - before == 2


async def test_the_chat_agent_proposes_closing_a_pr_with_a_comment(
    harness: Harness, tmp_path: Path
) -> None:
    """Closing a PR from chat waits on a card; approving it comments, then closes."""
    import httpx

    from auto_maintainer.web.app import create_app

    await _auto(harness, pr_close="auto")
    harness.forge.put_pr(_pr())
    harness.runner.on(
        "chat",
        lambda t: {
            "reply": "It duplicates #43; closing it once you approve.",
            "proposals": [
                {
                    "kind": "close",
                    "repo": "acme/widget",
                    "number": 42,
                    "body": "Closing as a duplicate of #43.",
                }
            ],
        },
    )
    app = create_app(harness.service, data_dir=tmp_path, allow_dev_login=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as maria:
        await maria.get("/auth/dev?login=maria")
        maria.headers["x-am-csrf"] = maria.cookies.get("am_csrf") or ""
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = (
            await maria.post(
                f"/api/chat/threads/{thread['id']}/messages",
                json={"text": "close this PR with a comment saying it's a duplicate"},
            )
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        answer = (await maria.get(f"/api/chat/threads/{thread['id']}/messages")).json()[
            -1
        ]
        await harness.settle()
        [proposal_id] = answer["proposals"]
        assert harness.forge.writes_of("close") == [], "nothing runs before approval"
        out = await maria.post(f"/api/proposals/{proposal_id}/approve", json={})
        assert out.status_code == 200, out.text
        await harness.settle()
    [comment] = harness.forge.writes_of("create_comment")
    assert "Closing as a duplicate of #43." in comment["body"]
    assert harness.forge.writes_of("close") == [{"repo": "acme/widget", "number": 42}]


async def test_the_chat_agent_proposes_commenting_on_an_issue(
    harness: Harness, tmp_path: Path
) -> None:
    """A chat comment proposal targeting an issue becomes an issue.comment draft
    that posts once approved, even when the repository keeps issue.comment at shadow."""
    import httpx

    from auto_maintainer.domain.actions import ActionKind
    from auto_maintainer.domain.ports import UserToken
    from auto_maintainer.domain.snapshot import IssueSnapshot
    from auto_maintainer.web.app import create_app

    await harness.service.a.user_tokens.set("maria", UserToken(token="m"))  # type: ignore[union-attr]
    harness.forge.issues[("acme/widget", 2021)] = IssueSnapshot(
        repo="acme/widget",
        number=2021,
        title="Bug report",
        body="Steps to reproduce",
        author="alice",
        url="https://github.com/acme/widget/issues/2021",
    )
    harness.runner.on(
        "chat",
        lambda t: {
            "reply": "I drafted a confirmation comment for issue #2021.",
            "proposals": [
                {
                    "kind": "comment",
                    "repo": "acme/widget",
                    "number": 2021,
                    "body": "Confirmed this bug on main; thanks @alice for the report.",
                }
            ],
        },
    )
    app = create_app(harness.service, data_dir=tmp_path, allow_dev_login=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as maria:
        await maria.get("/auth/dev?login=maria")
        maria.headers["x-am-csrf"] = maria.cookies.get("am_csrf") or ""
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = (
            await maria.post(
                f"/api/chat/threads/{thread['id']}/messages",
                json={"text": "confirm the bug on issue #2021"},
            )
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        answer = (await maria.get(f"/api/chat/threads/{thread['id']}/messages")).json()[
            -1
        ]
        await harness.settle()
        [proposal_id] = answer["proposals"]
        prop = await harness.store.get_proposal(proposal_id)
        assert prop is not None
        rec = await harness.store.get_action(prop.action_id)
        assert rec is not None and rec.action.kind == ActionKind.ISSUE_COMMENT
        assert rec.action.draft_for == "maria"
        assert harness.forge.writes_of("create_comment") == []

        out = await maria.post(
            f"/api/proposals/{proposal_id}/approve", json={"post_as_me": True}
        )
        assert out.status_code == 200, out.text
        await harness.settle()
    [comment] = harness.forge.writes_of("create_comment")
    assert comment["number"] == 2021 and comment["target"] == "issue"
    assert "Confirmed this bug on main" in comment["body"]
    assert len(harness.forge.issues[("acme/widget", 2021)].comments) == 1


async def test_chat_comment_target_disambiguates_pr_and_issue_with_same_number(
    harness: Harness, tmp_path: Path
) -> None:
    """When a PR and an issue share a number (as on GitLab), target='issue'
    creates an issue.comment and target='pr' creates a PR comment."""
    import httpx

    from auto_maintainer.domain.actions import ActionKind
    from auto_maintainer.domain.snapshot import IssueSnapshot
    from auto_maintainer.web.app import create_app

    await _auto(harness, comment_upsert="auto", issue_comment="auto")
    harness.forge.put_pr(_pr(number=42))
    harness.forge.issues[("acme/widget", 42)] = IssueSnapshot(
        repo="acme/widget",
        number=42,
        title="Same-numbered issue",
        body="Issue body",
        author="alice",
        url="https://gitlab.example/acme/widget/-/issues/42",
    )
    harness.runner.on(
        "chat",
        lambda t: {
            "reply": "Drafted comments.",
            "proposals": [
                {
                    "kind": "comment",
                    "repo": "acme/widget",
                    "number": 42,
                    "target": "issue",
                    "body": "Confirmed on issue 42.",
                },
                {
                    "kind": "comment",
                    "repo": "acme/widget",
                    "number": 42,
                    "target": "pr",
                    "body": "Looks good on PR 42.",
                },
                {
                    "kind": "comment",
                    "repo": "acme/widget",
                    "number": 999,
                    "body": "Nonexistent target.",
                },
            ],
        },
    )
    app = create_app(harness.service, data_dir=tmp_path, allow_dev_login=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as maria:
        await maria.get("/auth/dev?login=maria")
        maria.headers["x-am-csrf"] = maria.cookies.get("am_csrf") or ""
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = (
            await maria.post(
                f"/api/chat/threads/{thread['id']}/messages",
                json={"text": "comment on both"},
            )
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        answer = (await maria.get(f"/api/chat/threads/{thread['id']}/messages")).json()[
            -1
        ]
        await harness.settle()
        issue_prop_id, pr_prop_id = answer["proposals"]
        issue_prop = await harness.store.get_proposal(issue_prop_id)
        pr_prop = await harness.store.get_proposal(pr_prop_id)
        assert issue_prop is not None and pr_prop is not None
        issue_rec = await harness.store.get_action(issue_prop.action_id)
        pr_rec = await harness.store.get_action(pr_prop.action_id)
        assert (
            issue_rec is not None and issue_rec.action.kind == ActionKind.ISSUE_COMMENT
        )
        assert pr_rec is not None and pr_rec.action.kind == ActionKind.COMMENT_UPSERT

        out = await maria.post(f"/api/proposals/{issue_prop_id}/approve", json={})
        assert out.status_code == 200, out.text
        await harness.settle()
    assert len(harness.forge.issues[("acme/widget", 42)].comments) == 1
    assert harness.forge.prs[("acme/widget", 42)].comments == []


async def test_a_review_ranking_findings_p0_to_p3_posts(harness: Harness) -> None:
    """Review guides often rank findings P0 to P3; the review agent never sees the
    PR's priority, so those labels are not its tier and the review posts."""
    from auto_maintainer.domain.actions import (
        ActionKind,
        ReviewPostPayload,
        make_action,
    )

    await _auto(harness, review_post="propose")
    harness.forge.put_pr(_pr())
    body = (
        "### Findings\n\n- **P2 (`F1`)**: the loader drops the last batch.\n"
        "- **P3 (`F2`)**: a stale alias."
    )
    action = make_action(
        ActionKind.REVIEW_POST,
        "acme/widget",
        ReviewPostPayload(body=body),
        number=42,
        head_sha="a" * 40,
    )
    await harness.service.pipeline.submit(action)
    [proposal] = await harness.store.list_proposals(ProposalState.PENDING)
    assert not any("tier" in w for w in proposal.warnings), proposal.warnings
    await harness.service.pipeline.approve(proposal.id, "maria")
    await harness.settle()
    [posted] = harness.forge.writes_of("create_review")
    assert "**P2 (`F1`)**" in posted["body"]


async def test_a_refused_post_comes_back_as_a_draft(harness: Harness) -> None:
    """Text the leak guard refuses was never written: the draft goes back to the
    reviewer with the reason, and posts once after an edit."""
    from auto_maintainer.domain.actions import (
        ActionKind,
        ReviewPostPayload,
        make_action,
    )

    await _auto(harness, review_post="propose")
    harness.forge.put_pr(_pr())
    action = make_action(
        ActionKind.REVIEW_POST,
        "acme/widget",
        ReviewPostPayload(body="Looks fine; score: 78 overall."),
        number=42,
        head_sha="a" * 40,
    )
    await harness.service.pipeline.submit(action)
    [proposal] = await harness.store.list_proposals(ProposalState.PENDING)
    await harness.service.pipeline.approve(proposal.id, "maria")
    await harness.settle()
    assert not harness.forge.writes_of("create_review")
    back = await harness.store.get_proposal(proposal.id)
    assert back is not None and back.state == ProposalState.PENDING
    assert back.decided_by is None
    assert any(w.startswith("not done: leak guard") for w in back.warnings)

    await harness.service.pipeline.approve(
        proposal.id, "maria", {"body": "Looks fine."}
    )
    await harness.settle()
    assert len(harness.forge.writes_of("create_review")) == 1
    done = await harness.store.get_proposal(proposal.id)
    assert done is not None and done.state == ProposalState.EXECUTED


async def test_a_requested_draft_outlives_a_push_and_posts_on_its_commit(
    harness: Harness,
) -> None:
    """The reviewer who asked for a draft may post it after the author pushed: it
    reviews its own commit. A draft nobody asked for gives way to the new head."""
    from auto_maintainer.domain.actions import (
        ActionKind,
        ReviewPostPayload,
        make_action,
    )

    await _auto(harness, review_post="propose")
    harness.forge.put_pr(_pr())

    def draft(discriminator: str, draft_for: str | None):
        action = make_action(
            ActionKind.REVIEW_POST,
            "acme/widget",
            ReviewPostPayload(body=f"Review {discriminator}."),
            number=42,
            head_sha="a" * 40,
            discriminator=discriminator,
        )
        return action.model_copy(update={"draft_for": draft_for})

    asked, scanned = draft("asked", "maria"), draft("scan", None)
    for action in (asked, scanned):
        await harness.service.pipeline.submit(action)
    harness.forge.put_pr(
        (await harness.forge.get_pr("acme/widget", 42)).model_copy(
            update={"head_sha": "b" * 40}
        )
    )
    await harness.service.pipeline.supersede_stale("acme/widget", 42, "b" * 40)
    pending = {
        (await harness.store.get_action(p.action_id)).action.id: p
        for p in await harness.store.list_proposals(ProposalState.PENDING)
    }
    assert set(pending) == {asked.id}

    await harness.service.pipeline.approve(pending[asked.id].id, "maria")
    await harness.settle()
    [posted] = harness.forge.writes_of("create_review")
    assert posted["commit_sha"] == "a" * 40


async def test_supersede_review_drafts_clears_older_review_items_and_keeps_same_head_and_unrelated(
    harness: Harness,
) -> None:
    """When a newer review runs at head ``b``, pending review drafts (even with
    ``draft_for``), ``review.update`` drafts, and pending items from earlier
    ``review``/``followup`` runs at older heads are superseded, while same-head
    review drafts and unrelated proposals stay."""
    from auto_maintainer.domain.actions import (
        ActionKind,
        FixPrPayload,
        LabelPayload,
        Provenance,
        RequestReviewersPayload,
        ReviewPostPayload,
        ReviewUpdatePayload,
        ThreadReplyPayload,
        make_action,
    )

    await _auto(
        harness,
        review_post="propose",
        review_update="propose",
        label_apply="propose",
        pr_request_reviewers="propose",
        thread_reply="propose",
    )
    harness.forge.put_pr(_pr())

    older_draft = make_action(
        ActionKind.REVIEW_POST,
        "acme/widget",
        ReviewPostPayload(body="Older review."),
        number=42,
        head_sha="a" * 40,
        discriminator="old-review",
        draft_for="maria",
    ).model_copy(update={"provenance": Provenance(job_id="job_old", playbook="review")})
    older_update = make_action(
        ActionKind.REVIEW_UPDATE,
        "acme/widget",
        ReviewUpdatePayload(
            target="review", target_id=7, body="Edited older review.", revises="act_1"
        ),
        number=42,
        head_sha="a" * 40,
        discriminator="old-update",
        draft_for="maria",
    )
    older_label = make_action(
        ActionKind.LABEL_APPLY,
        "acme/widget",
        LabelPayload(roles=["changes_requested"]),
        number=42,
        head_sha="a" * 40,
        discriminator="review",
        draft_for="maria",
    ).model_copy(update={"provenance": Provenance(job_id="job_old", playbook="review")})
    older_reviewers = make_action(
        ActionKind.PR_REQUEST_REVIEWERS,
        "acme/widget",
        RequestReviewersPayload(logins=["walt"]),
        number=42,
        head_sha="a" * 40,
        draft_for="maria",
    ).model_copy(update={"provenance": Provenance(job_id="job_old", playbook="review")})
    older_reply = make_action(
        ActionKind.THREAD_REPLY,
        "acme/widget",
        ThreadReplyPayload(comment_id=9, body="Resolved."),
        number=42,
        head_sha="a" * 40,
        discriminator="F1",
        draft_for="maria",
    ).model_copy(
        update={"provenance": Provenance(job_id="job_old_fu", playbook="followup")}
    )
    same_head_draft = make_action(
        ActionKind.REVIEW_POST,
        "acme/widget",
        ReviewPostPayload(body="Same-head other agent."),
        number=42,
        head_sha="b" * 40,
        discriminator="same-head",
        draft_for="walt",
    ).model_copy(update={"provenance": Provenance(job_id="job_b", playbook="review")})
    unrelated_triage = make_action(
        ActionKind.LABEL_APPLY,
        "acme/widget",
        LabelPayload(labels=["bug"]),
        number=42,
        head_sha="a" * 40,
        discriminator="triage",
    ).model_copy(update={"provenance": Provenance(job_id="job_tri", playbook="triage")})
    unrelated_fix = make_action(
        ActionKind.PR_FIX,
        "acme/widget",
        FixPrPayload(
            title="Fix",
            body="Fixes the bug.",
            patch="diff --git a/x b/x\n",
            base_sha="a" * 40,
            requested_by="maria",
        ),
        number=42,
        head_sha="a" * 40,
        discriminator="fix-1",
        draft_for="maria",
    ).model_copy(update={"provenance": Provenance(job_id="job_fix", playbook="fix")})
    excluded_job_item = make_action(
        ActionKind.REVIEW_POST,
        "acme/widget",
        ReviewPostPayload(body="Excluded job."),
        number=42,
        head_sha="a" * 40,
        discriminator="excluded",
        draft_for="maria",
    ).model_copy(update={"provenance": Provenance(job_id="job_cur", playbook="review")})

    for action in (
        older_draft,
        older_update,
        older_label,
        older_reviewers,
        older_reply,
        same_head_draft,
        unrelated_triage,
        unrelated_fix,
        excluded_job_item,
    ):
        await harness.service.pipeline.submit(action)

    cleared = await harness.service.pipeline.supersede_review_drafts(
        "acme/widget", 42, "b" * 40, exclude_job_id="job_cur"
    )
    assert cleared == 5
    pending_ids = {
        p.action_id for p in await harness.store.list_proposals(ProposalState.PENDING)
    }
    assert pending_ids == {
        same_head_draft.id,
        unrelated_triage.id,
        unrelated_fix.id,
        excluded_job_item.id,
    }
    for superseded_action in (
        older_draft,
        older_update,
        older_label,
        older_reviewers,
        older_reply,
    ):
        rec = await harness.store.get_action(superseded_action.id)
        prop = await harness.store.proposal_for_action(superseded_action.id)
        assert rec is not None and rec.status == ActionStatus.SUPERSEDED
        assert prop is not None and prop.state == ProposalState.SUPERSEDED

    # A late-finishing older job checking current head does not supersede a newer draft.
    from auto_maintainer.domain.events import Event, EventKind
    from auto_maintainer.domain.records import Job
    from auto_maintainer.playbooks.requests import supersede_older_reviews

    await harness.store.save_snapshot(_pr().model_copy(update={"head_sha": "b" * 40}))
    ctx = await harness.service.context_for(
        Job(playbook="review", key="late", repo="acme/widget", number=42),
        Event(kind=EventKind.PR_SYNCHRONIZED, repo="acme/widget", number=42),
    )
    assert (
        await supersede_older_reviews(
            ctx, "acme/widget", 42, "a" * 40, check_current=True
        )
        == 0
    )
    kept = await harness.store.proposal_for_action(same_head_draft.id)
    assert kept is not None and kept.state == ProposalState.PENDING


async def test_a_post_the_policy_refuses_after_approval_stays_a_draft(
    harness: Harness,
) -> None:
    """One review per head commit: a second draft for a commit already reviewed is
    refused when approved, and goes back to its reviewers with the reason."""
    from auto_maintainer.domain.actions import (
        ActionKind,
        ReviewPostPayload,
        make_action,
    )

    await _auto(harness, review_post="propose")
    harness.forge.put_pr(_pr())
    first, second = (
        make_action(
            ActionKind.REVIEW_POST,
            "acme/widget",
            ReviewPostPayload(body=f"Review {n}.", runtime=n),
            number=42,
            head_sha="a" * 40,
            discriminator=n,
        )
        for n in ("codex", "claude-code")
    )
    for action in (first, second):
        await harness.service.pipeline.submit(action)
    proposals = {
        p.action_id: p
        for p in await harness.store.list_proposals(ProposalState.PENDING)
    }
    await harness.service.pipeline.approve(proposals[first.id].id, "maria")
    await harness.settle()
    await harness.service.pipeline.approve(proposals[second.id].id, "maria")
    await harness.settle()
    assert len(harness.forge.writes_of("create_review")) == 1
    back = await harness.store.get_proposal(proposals[second.id].id)
    assert back is not None and back.state == ProposalState.PENDING
    assert any("already ran for this head" in w for w in back.warnings), back.warnings


async def test_a_draft_for_someone_is_kept_even_when_both_accounts_already_posted(
    harness: Harness,
) -> None:
    """``ONE_PER_SHA`` caps the service's own account at one review per head SHA;
    a person who explicitly requests a review draft still gets it on an
    already-reviewed commit and can approve posting it as themselves."""
    from auto_maintainer.domain.actions import (
        Action,
        ActionKind,
        ActionStatus,
        ReviewPostPayload,
        make_action,
    )
    from auto_maintainer.domain.ports import UserToken
    from auto_maintainer.domain.records import ActionRecord

    await _auto(harness, review_post="propose")
    harness.forge.put_pr(_pr())

    def review(name: str, draft_for: str | None = "maria") -> Action:
        return make_action(
            ActionKind.REVIEW_POST,
            "acme/widget",
            ReviewPostPayload(body=f"Review {name}.", runtime=name),
            number=42,
            head_sha="a" * 40,
            discriminator=name,
            draft_for=draft_for,
        )

    await harness.store.add_action(
        ActionRecord(
            action=review("hers"), status=ActionStatus.EXECUTED, post_as="maria"
        )
    )
    await harness.store.add_action(
        ActionRecord(action=review("service's", None), status=ActionStatus.EXECUTED)
    )

    # Automated / unrequested review by the service is still blocked by ONE_PER_SHA.
    refused = await harness.service.pipeline.submit(review("auto-again", None))
    assert refused.status == ActionStatus.DENIED
    assert refused.decision is not None
    assert refused.decision.rule == "limit.one_per_sha"

    # A person's requested draft is kept and can be approved as themselves.
    kept = await harness.service.pipeline.submit(review("third", "maria"))
    assert kept.status == ActionStatus.PROPOSED
    prop = await harness.store.proposal_for_action(kept.action.id)
    assert prop is not None
    assert harness.service.a.user_tokens is not None
    await harness.service.a.user_tokens.set("maria", UserToken(token="m"))
    await harness.service.pipeline.approve(prop.id, "maria", post_as="maria")
    after = await harness.store.get_action(kept.action.id)
    assert after is not None and after.status in (
        ActionStatus.QUEUED,
        ActionStatus.INTENT,
        ActionStatus.EXECUTED,
    )


async def test_a_comment_on_a_line_the_diff_does_not_show_goes_in_the_review(
    harness: Harness,
) -> None:
    """The forge refuses a whole review over one inline comment on a line outside
    its diff, so such a comment is posted in the main comment, under its place."""
    await _auto(harness, review_post="propose")
    harness.forge.put_pr(_pr())
    harness.forge.diffs[("acme/widget", 42)] = (
        "diff --git a/src/loader.py b/src/loader.py\n--- a/src/loader.py\n"
        "+++ b/src/loader.py\n@@ -30,4 +30,6 @@ def load():\n ctx\n+new\n+new\n ctx\n"
    )
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.queue("review", REVIEW)
    harness.runner.queue("verify", {"verdicts": [{"id": "F1", "confirmed": True}]})
    await harness.poll()
    [proposal] = [
        p
        for p in await harness.store.list_proposals(ProposalState.PENDING)
        if (await harness.store.get_action(p.action_id)).action.kind == "review.post"
    ]
    await harness.service.pipeline.approve(proposal.id, "maria")
    await harness.settle()
    [posted] = harness.forge.writes_of("create_review")
    assert posted["comments"] == []
    assert "`src/loader.py:12`" in posted["body"] and "Off-by-one" in posted["body"]


async def test_a_review_the_forge_refuses_goes_back_to_its_reviewers(
    harness: Harness,
) -> None:
    from auto_maintainer.forges.github.client import GitHubError

    await _auto(harness, review_post="propose")
    harness.forge.put_pr(_pr())
    harness.runner.on("triage", lambda t: {"summary": "s", "labels": []})
    harness.runner.queue("review", REVIEW)
    harness.runner.queue("verify", {"verdicts": [{"id": "F1", "confirmed": True}]})
    await harness.poll()
    [proposal] = [
        p
        for p in await harness.store.list_proposals(ProposalState.PENDING)
        if (await harness.store.get_action(p.action_id)).action.kind == "review.post"
    ]
    harness.forge.fail_next["create_review"] = GitHubError(
        422,
        "POST /repos/acme/widget/pulls/42/reviews: Unprocessable Entity "
        "(Line could not be resolved)",
    )
    await harness.service.pipeline.approve(proposal.id, "maria")
    await harness.settle()
    again = await harness.store.get_proposal(proposal.id)
    assert again is not None and again.state == ProposalState.PENDING
    assert any("Line could not be resolved" in w for w in again.warnings)
    await harness.service.pipeline.approve(proposal.id, "maria")
    await harness.settle()
    assert len(harness.forge.writes_of("create_review")) == 1


async def test_roles_people_give_on_github_show_here(harness: Harness) -> None:
    """A review request someone made on GitHub makes a reviewer and an assignee an
    owner; GitHub's own requests of code owners do not. A role someone removed here
    stays removed, and one GitHub withdraws goes unless its reviewer reviewed."""
    from auto_maintainer.domain.snapshot import Review, ReviewEventState
    from auto_maintainer.engine.poller import sync_roles

    store = harness.store
    pr = _pr().model_copy(
        update={
            "requested_reviewers": ["carol", "owen"],
            "requested_directly": ["carol"],
            "assignees": ["dave", "alice"],
            "author": "alice",
        }
    )

    def roles() -> set[tuple[str, str, str]]:
        return {(a.login, a.role, a.kind) for a in held}

    assert await sync_roles(store, pr)
    held = await store.list_assignees(pr.repo, pr.number)
    assert roles() == {("carol", "reviewer", "forge"), ("dave", "owner", "forge")}
    assert {a.by for a in held} == {"GitHub"}
    assert not await sync_roles(store, pr), "nothing new on GitHub"

    await store.remove_assignee(pr.repo, pr.number, "dave", "owner")
    assert not await sync_roles(store, pr)
    held = await store.list_assignees(pr.repo, pr.number)
    assert roles() == {("carol", "reviewer", "forge")}, "removed here, not given back"

    reviewed = pr.model_copy(
        update={
            "requested_reviewers": ["erin"],
            "requested_directly": ["erin"],
            "assignees": [],
            "reviews": [Review(id=1, author="carol", state=ReviewEventState.COMMENTED)],
        }
    )
    assert await sync_roles(store, reviewed)
    held = await store.list_assignees(pr.repo, pr.number)
    assert roles() == {
        ("carol", "reviewer", "forge"),
        ("erin", "reviewer", "forge"),
    }, "carol reviewed, so GitHub's request ended, not her role"
    withdrawn = reviewed.model_copy(update={"requested_directly": []})
    assert await sync_roles(store, withdrawn)
    held = await store.list_assignees(pr.repo, pr.number)
    assert roles() == {("carol", "reviewer", "forge")}, "erin was un-asked first"


async def test_a_maintainers_rerun_command_runs_past_the_rerun_budget(
    harness: Harness,
) -> None:
    from auto_maintainer.domain.actions import ActionKind, RerunPayload, make_action
    from auto_maintainer.domain.events import Event
    from auto_maintainer.domain.records import ActionRecord

    await _auto(harness, ci_rerun_failed="auto")
    harness.forge.set_permission("acme/widget", "bob", Permission.WRITE)
    failed = CheckRun(
        id=7,
        name="unit",
        workflow="CI",
        status=CheckStatus.COMPLETED,
        conclusion=CheckConclusion.FAILURE,
        run_id=99,
        run_attempt=3,
    )
    pr = _pr(checks=[failed])
    harness.forge.put_pr(pr)
    # Earlier automatic reruns of run 99 at this head used the whole budget.
    for n in range(2):
        await harness.store.add_action(
            ActionRecord(
                action=make_action(
                    ActionKind.CI_RERUN_FAILED,
                    "acme/widget",
                    RerunPayload(run_id=99),
                    number=42,
                    head_sha=pr.head_sha,
                    discriminator=f"earlier:{n}",
                ),
                status=ActionStatus.EXECUTED,
            )
        )

    async def rerun(author: str, comment_id: int) -> ActionStatus:
        await harness.emit(
            Event(
                kind=EventKind.PR_COMMENT,
                repo="acme/widget",
                number=42,
                payload={
                    "author": author,
                    "comment_id": comment_id,
                    "commands": [{"name": "rerun", "args": []}],
                },
            )
        )
        await harness.settle()
        [record] = [
            r
            for r in await harness.store.list_actions(
                repo="acme/widget", kinds=[ActionKind.CI_RERUN_FAILED]
            )
            if r.action.provenance.requested_by == author
        ]
        return record.status

    # The PR's author has one rerun per commit, within the budget.
    assert await rerun(pr.author, 1) == ActionStatus.NOOP
    assert harness.forge.writes_of("rerun_failed_jobs") == []
    assert await rerun("bob", 2) == ActionStatus.EXECUTED
    assert harness.forge.writes_of("rerun_failed_jobs") == [
        {"repo": "acme/widget", "run_id": 99}
    ]


async def test_a_rerun_approved_from_chat_runs_past_the_rerun_budget(
    harness: Harness, tmp_path: Path
) -> None:
    import httpx

    from auto_maintainer.domain.actions import ActionKind, RerunPayload, make_action
    from auto_maintainer.domain.records import ActionRecord
    from auto_maintainer.web.app import create_app

    await _auto(harness, ci_rerun_failed="auto")
    pr = _pr()
    harness.forge.put_pr(pr)
    # Earlier automatic reruns of run 99 at this head used the whole budget.
    for n in range(2):
        await harness.store.add_action(
            ActionRecord(
                action=make_action(
                    ActionKind.CI_RERUN_FAILED,
                    "acme/widget",
                    RerunPayload(run_id=99),
                    number=42,
                    head_sha=pr.head_sha,
                    discriminator=f"earlier:{n}",
                ),
                status=ActionStatus.EXECUTED,
            )
        )
    harness.runner.on(
        "chat",
        lambda t: {
            "reply": "Rerunning it once you approve.",
            "proposals": [
                {"kind": "rerun", "repo": "acme/widget", "number": 42, "run_id": 99}
            ],
        },
    )
    app = create_app(harness.service, data_dir=tmp_path, allow_dev_login=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as maria:
        await maria.get("/auth/dev?login=maria")
        maria.headers["x-am-csrf"] = maria.cookies.get("am_csrf") or ""
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = (
            await maria.post(
                f"/api/chat/threads/{thread['id']}/messages",
                json={"text": "rerun the failed CI"},
            )
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        answer = (await maria.get(f"/api/chat/threads/{thread['id']}/messages")).json()[
            -1
        ]
        await harness.settle()
        [proposal_id] = answer["proposals"]
        out = await maria.post(f"/api/proposals/{proposal_id}/approve", json={})
        assert out.status_code == 200, out.text
        await harness.settle()
    assert harness.forge.writes_of("rerun_failed_jobs") == [
        {"repo": "acme/widget", "run_id": 99}
    ]


async def test_a_refused_fix_push_returns_draft_to_pending_for_retry(
    harness: Harness,
) -> None:
    """When ``pr.fix`` fails during git push before anything reaches the remote
    (such as HTTP 403 on a contributor fork), the draft goes back to pending with
    the error as a warning so the maintainer can switch delivery mode and retry."""
    from auto_maintainer.domain.actions import ActionKind, FixPrPayload, make_action
    from auto_maintainer.domain.settings import UserToken
    from auto_maintainer.subproc import ProcError, ProcResult

    await _auto(harness, pr_fix="propose")
    harness.forge.put_pr(_pr(head_repo="fork/widget", head_ref="feat"))
    await harness.service.a.user_tokens.set("maria", UserToken(token="t"))
    publisher = await harness.service.a.publisher_for_user("maria", None)  # type: ignore[misc]
    assert publisher is not None

    action = make_action(
        ActionKind.PR_FIX,
        "acme/widget",
        FixPrPayload(
            title="Fix bug",
            body="Fixes the issue.",
            patch="diff --git a/a.py b/a.py\n",
            base_sha="a" * 40,
            target="branch",
            requested_by="maria",
        ),
        number=42,
        head_sha="a" * 40,
        draft_for="maria",
    )
    await harness.service.pipeline.submit(action)
    [proposal] = await harness.store.list_proposals(ProposalState.PENDING)

    publisher.fail_next = ProcError(
        ["git", "push", "https://github.com/fork/widget.git", "HEAD:refs/heads/feat"],
        ProcResult(
            exit_code=128,
            stdout="",
            stderr="remote: Permission to fork/widget.git denied to maria (HTTP 403)\n",
            duration_seconds=0.1,
        ),
    )
    await harness.service.pipeline.approve(proposal.id, "maria", post_as="maria")
    await harness.settle()

    assert publisher.published == []
    back = await harness.store.get_proposal(proposal.id)
    assert back is not None and back.state == ProposalState.PENDING
    assert back.decided_by is None and back.decided_at is None
    assert any(
        w.startswith("not done: push failed:") and "HTTP 403" in w
        for w in back.warnings
    ), back.warnings
    rec = await harness.store.get_action(action.id)
    assert rec is not None and rec.status == ActionStatus.FAILED
    assert rec.error and "HTTP 403" in rec.error

    # Switch delivery mode to opening a fix PR and approve again.
    await harness.service.pipeline.approve(
        proposal.id,
        "maria",
        {**action.payload, "target": "pr"},
        post_as="maria",
    )
    await harness.settle()

    assert len(publisher.published) == 1
    assert publisher.published[0]["push_to"] == "maria/widget"
    assert publisher.published[0]["branch"].startswith("am/fix-42-")
    [created] = harness.forge.writes_of("create_pr")
    assert created["repo"] == "fork/widget"
    assert created["head"] == f"maria:{publisher.published[0]['branch']}"
    done = await harness.store.get_proposal(proposal.id)
    assert done is not None and done.state == ProposalState.EXECUTED
    assert not any(w.startswith("not done: ") for w in done.warnings)
    rec = await harness.store.get_action(action.id)
    assert rec is not None and rec.status == ActionStatus.EXECUTED
    assert rec.error is None


async def test_pr_fix_refuses_creating_branch_on_main_repo(harness: Harness) -> None:
    """Creating a new branch on the main repository is forbidden: if no separate
    personal fork exists, pr.fix refuses without pushing; pushing to an existing
    main-repo PR branch passes allow_create=False."""
    from auto_maintainer.domain.actions import ActionKind, FixPrPayload, make_action
    from auto_maintainer.domain.settings import UserToken

    await _auto(harness, pr_fix="propose")
    harness.forge.put_pr(_pr(head_repo="acme/widget", head_ref="existing-branch"))
    await harness.service.a.user_tokens.set("maria", UserToken(token="t"))
    publisher = await harness.service.a.publisher_for_user("maria", None)  # type: ignore[misc]
    assert publisher is not None

    # 1. If ensure_fork returns the main repo itself, opening a PR refuses cleanly.
    harness.forge.forks[("maria", "acme/widget")] = "acme/widget"
    action = make_action(
        ActionKind.PR_FIX,
        "acme/widget",
        FixPrPayload(
            title="Fix bug",
            body="Fixes it.",
            patch="diff --git a/a.py b/a.py\n",
            base_sha="a" * 40,
            target="pr",
            requested_by="maria",
        ),
        number=42,
        head_sha="a" * 40,
        draft_for="maria",
    )
    await harness.service.pipeline.submit(action)
    [proposal] = await harness.store.list_proposals(ProposalState.PENDING)
    await harness.service.pipeline.approve(proposal.id, "maria", post_as="maria")
    await harness.settle()
    assert publisher.published == []
    back = await harness.store.get_proposal(proposal.id)
    assert back is not None and back.state == ProposalState.PENDING
    assert any("main repository" in w for w in back.warnings), back.warnings

    # 2. Updating an existing branch on the main repo passes allow_create=False.
    await harness.service.pipeline.approve(
        proposal.id,
        "maria",
        {**action.payload, "target": "branch"},
        post_as="maria",
    )
    await harness.settle()
    assert len(publisher.published) == 1
    assert publisher.published[0]["push_to"] == "acme/widget"
    assert publisher.published[0]["branch"] == "existing-branch"
    assert publisher.published[0]["allow_create"] is False


async def test_a_timed_out_fix_push_stays_failed(harness: Harness) -> None:
    """A timed-out git push may have reached the remote, so it marks the proposal
    failed instead of silently returning it to pending."""
    from auto_maintainer.domain.actions import ActionKind, FixPrPayload, make_action
    from auto_maintainer.domain.settings import UserToken
    from auto_maintainer.subproc import ProcError, ProcResult

    await _auto(harness, pr_fix="propose")
    harness.forge.put_pr(_pr())
    await harness.service.a.user_tokens.set("maria", UserToken(token="t"))
    publisher = await harness.service.a.publisher_for_user("maria", None)  # type: ignore[misc]
    assert publisher is not None

    action = make_action(
        ActionKind.PR_FIX,
        "acme/widget",
        FixPrPayload(
            title="Fix bug",
            body="Fixes the issue.",
            patch="diff --git a/a.py b/a.py\n",
            base_sha="a" * 40,
            target="branch",
            requested_by="maria",
        ),
        number=42,
        head_sha="a" * 40,
        draft_for="maria",
    )
    await harness.service.pipeline.submit(action)
    [proposal] = await harness.store.list_proposals(ProposalState.PENDING)

    publisher.fail_next = ProcError(
        ["git", "push"],
        ProcResult(
            exit_code=-1,
            stdout="",
            stderr="timed out",
            duration_seconds=900.0,
            timed_out=True,
        ),
    )
    await harness.service.pipeline.approve(proposal.id, "maria", post_as="maria")
    await harness.settle()

    failed = await harness.store.get_proposal(proposal.id)
    assert failed is not None and failed.state == ProposalState.FAILED
