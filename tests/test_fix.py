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

"""PR fixes (design 5.5): connecting ``FixPlaybook`` to the repository's configured
test machine (``lab --sync`` / ``lab --``), broadening context with unresolved review
threads and recent commits, and allowing contract/design invariant tightening."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from auto_maintainer.domain.actions import (
    ActionKind,
    ActionStatus,
    ReviewPostPayload,
    make_action,
)
from auto_maintainer.domain.agents import AgentResult, AgentTask, TaskKind
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.markers import build_marker
from auto_maintainer.domain.profile import LabBinding
from auto_maintainer.domain.records import ActionRecord
from auto_maintainer.domain.settings import LabMachine
from auto_maintainer.domain.snapshot import (
    Commit,
    IssueComment,
    PrFile,
    Review,
    ReviewEventState,
    ReviewThread,
    ThreadComment,
)
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness

REPO = "acme/widget"


def _fixer(task: AgentTask) -> Any:
    if task.mode == "read_only":
        return {
            "title": "fix(core): enforce wrapper invariant",
            "summary": "Tightens the wrapper contract and adds regression tests.",
            "fixed": [{"id": "F1", "change": "enforce wrapper contract"}],
        }
    (Path(task.workdir) / "src").mkdir(parents=True, exist_ok=True)
    (Path(task.workdir) / "src" / "wrapper.py").write_text("x = 2\n")
    return AgentResult(
        runtime="scripted",
        ok=True,
        text="Fixed F1 and verified pytest passed on the test machine.",
    )


async def _seed_review(h: Harness, number: int, sha: str) -> str:
    record, _ = await h.service.store.add_action(
        ActionRecord(
            action=make_action(
                ActionKind.REVIEW_POST,
                REPO,
                ReviewPostPayload(
                    body="### Review",
                    kind="review",
                    result={
                        "summary": "Needs fix.",
                        "findings": [
                            {
                                "id": "F1",
                                "severity": "major",
                                "category": "correctness",
                                "title": "Wrapper drops mixed-precision cast",
                                "body": "Submodule wrapper contract is violated.",
                                "path": "src/wrapper.py",
                                "line": 12,
                            }
                        ],
                        "recommendation": "Changes",
                    },
                ),
                number=number,
                head_sha=sha,
                discriminator="review-seed",
            ),
            status=ActionStatus.SHADOWED,
        )
    )
    return record.action.id


async def test_fix_opens_lab_session_syncs_and_broadens_context(tmp_path: Path) -> None:
    """When a repository has a configured test machine, ``FixPlaybook`` opens a
    ``lab.reproduce`` session, allows ``lab --sync``, includes all unresolved review
    threads/comments and recent commits plus contract-tightening guidance, and closes
    the session afterwards."""
    h = await Harness.create(tmp_path)
    try:
        sha = "c" * 40
        h.forge.put_pr(
            make_pr(
                number=88,
                sha=sha,
                files=[PrFile(path="src/wrapper.py")],
                commits=[
                    Commit(
                        sha="a" * 40,
                        message="feat: initial wrapper",
                        author_login="alice",
                    ),
                    Commit(
                        sha="b" * 40,
                        message="fix: patch cpu offload",
                        author_login="alice",
                    ),
                    Commit(
                        sha=sha, message="fix: patch meta init", author_login="alice"
                    ),
                ],
                threads=[
                    ReviewThread(
                        id="th_open",
                        is_resolved=False,
                        path="src/optim.py",
                        line=42,
                        comments=[
                            ThreadComment(
                                id=101,
                                author="reviewer1",
                                body="capturable=True bypasses build_adam here.",
                                commit_sha="b" * 40,
                            )
                        ],
                    ),
                    ReviewThread(
                        id="th_resolved",
                        is_resolved=True,
                        path="src/old.py",
                        line=5,
                        comments=[
                            ThreadComment(
                                id=102,
                                author="reviewer1",
                                body="Already fixed typo in old.py.",
                                commit_sha="a" * 40,
                            )
                        ],
                    ),
                ],
                reviews=[
                    Review(
                        id=201,
                        author="reviewer2",
                        state=ReviewEventState.CHANGES_REQUESTED,
                        body="Please also update the PR description table after dropping block LoRA.",
                        commit_sha="b" * 40,
                    )
                ],
                comments=[
                    IssueComment(
                        id=301,
                        author="reviewer2",
                        body="Remember to verify GPU unit tests on the A800.",
                    ),
                    IssueComment(
                        id=302,
                        author="am-bot",
                        body=f"{build_marker('hygiene', 88, sha, 'act_h1')}\nHygiene passed.",
                    ),
                ],
            )
        )
        h.service.info.machines["gpu-01"] = LabMachine(
            description="8x A800, pytest available in /opt/venv"
        )
        prof = await h.service.profiles.active(REPO)
        assert prof is not None
        prof.labs["gpu-01"] = LabBinding(use=True)
        review_id = await _seed_review(h, 88, sha)
        h.runner.on("fix", _fixer)

        await h.emit(
            Event(
                kind=EventKind.DASHBOARD_COMMAND,
                repo=REPO,
                number=88,
                payload={"command": "fix", "by": "maria", "review": review_id},
            )
        )

        runner = h.service.a.lab_runner
        [opened] = runner.reproduced
        assert opened["payload"].lab == "gpu-01"
        assert opened["payload"].sides == ["head"]
        assert opened["payload"].wants_gpu and not opened["payload"].needs_gpu
        [work, describe] = [t for t in h.runner.tasks if t.kind == TaskKind.FIX]
        assert work.lab_session == f"token-{opened['session']}"
        assert work.env.get("AM_LAB_SOCKET")
        assert runner.synced[opened["session"]] == str(work.workdir)
        assert describe.mode == "read_only" and describe.lab_session is None
        assert opened["session"] in runner.closed

        assert "lab --sync" in work.prompt and "lab -- 'COMMAND'" in work.prompt
        assert "tighten the underlying design or contract invariants" in work.prompt
        assert (
            "Never add production branches or fallbacks solely to appease"
            in work.prompt
        )
        assert "capturable=True bypasses build_adam" in work.prompt
        assert "Already fixed typo in old.py" not in work.prompt
        assert "update the PR description table" in work.prompt
        assert "verify GPU unit tests on the A800" in work.prompt
        assert "Hygiene passed." not in work.prompt
        assert "patch cpu offload" in work.prompt and "patch meta init" in work.prompt

        [job] = [j for j in await h.store.list_jobs(limit=20) if j.playbook == "fix"]
        assert job.result and job.result["tested_on"] == "gpu-01"
    finally:
        await h.close()


async def test_fix_falls_back_cleanly_without_test_machine(tmp_path: Path) -> None:
    """Without a configured test machine, ``FixPlaybook`` still runs the fix without
    opening a lab session and keeps the no-local-code guidance."""
    h = await Harness.create(tmp_path)
    try:
        sha = "d" * 40
        h.forge.put_pr(
            make_pr(
                number=89,
                sha=sha,
                files=[PrFile(path="src/wrapper.py")],
                commits=[Commit(sha=sha, message="feat: wrapper")],
            )
        )
        review_id = await _seed_review(h, 89, sha)
        h.runner.on("fix", _fixer)

        await h.emit(
            Event(
                kind=EventKind.DASHBOARD_COMMAND,
                repo=REPO,
                number=89,
                payload={"command": "fix", "by": "maria", "review": review_id},
            )
        )

        assert h.service.a.lab_runner.reproduced == []
        [work, _] = [t for t in h.runner.tasks if t.kind == TaskKind.FIX]
        assert work.lab_session is None
        assert "Run the repository's code only on its test machines" in work.prompt
        assert "lab --sync" not in work.prompt
    finally:
        await h.close()
