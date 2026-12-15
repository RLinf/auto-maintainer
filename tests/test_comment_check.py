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

"""Comment checks: an agent reads only each open comment and the code around it,
the results count toward review progress, and a person resolves a comment as
themselves."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.agents import AgentTask
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.review_progress import checks_key
from auto_maintainer.domain.settings import UserToken
from auto_maintainer.domain.snapshot import ReviewThread, ThreadComment
from auto_maintainer.testing.demo import build_demo
from auto_maintainer.web.app import create_app

REPO = "acme/widget"
DIFF = (
    "diff --git a/src/loader.py b/src/loader.py\n--- a/src/loader.py\n"
    "+++ b/src/loader.py\n@@ -1,3 +1,4 @@\n def load(batch):\n+    if not batch: return []\n"
    "diff --git a/README.md b/README.md\n+docs\n"
)


@pytest.fixture
async def demo(tmp_path: Path):
    h = await build_demo(tmp_path)
    h.forge.set_permission(REPO, "walt", Permission.WRITE)
    pr = await h.forge.get_pr(REPO, 42)
    threads = [
        ReviewThread(
            id="T_open",
            path="src/loader.py",
            line=2,
            comments=[
                ThreadComment(
                    id=501,
                    author="bob",
                    body="Return early on an empty batch.\nIt crashes today.",
                    commit_sha="0" * 40,
                )
            ],
        ),
        ReviewThread(
            id="T_done",
            path="README.md",
            is_resolved=True,
            comments=[ThreadComment(id=502, author="bob", body="Typo")],
        ),
        ReviewThread(
            id="T_self",
            path="src/loader.py",
            comments=[ThreadComment(id=503, author=pr.author, body="Note to self")],
        ),
    ]
    pr = pr.model_copy(update={"threads": threads})
    h.forge.put_pr(pr)
    await h.store.save_snapshot(pr)
    h.service.a.workspace.diff_text = DIFF
    checkout = (
        h.service.a.workspace.root / f"{REPO.replace('/', '__')}-42-{pr.head_sha[:7]}"
    )
    (checkout / "src").mkdir(parents=True)
    (checkout / "src/loader.py").write_text(
        "def load(batch):\n    if not batch: return []\n"
    )
    asked: list[AgentTask] = []

    def answer(task: AgentTask) -> dict[str, Any]:
        asked.append(task)
        return {
            "items": [
                {
                    "id": "c1",
                    "summary": "Return early when the batch is empty",
                    "status": "addressed",
                    "reason": "load() now returns [] for an empty batch",
                    "fixed_in": pr.head_sha[:7],
                },
                {
                    "id": "c2",
                    "summary": "Note to self",
                    "status": "open",
                    "reason": "still open",
                },
            ]
        }

    h.runner.on("comment_check", answer)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    yield h, app, asked
    await h.close()


@contextlib.asynccontextmanager
async def _as(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


async def test_a_check_reads_only_each_comment_and_its_code(demo) -> None:
    h, app, asked = demo
    async with _as(app, "maria") as maria:
        started = await maria.post(f"/api/prs/{REPO}/42/comment-check", json={})
        assert started.status_code == 200
        await h.settle()
        [task] = asked
        assert task.budget == "quick"
        assert "Return early on an empty batch." in task.prompt
        assert "+    if not batch: return []" in task.prompt, "its file's changes"
        assert "README.md" not in task.prompt, "only the commented file's changes"
        assert "    2      if not batch" in task.prompt, "the code around its line"
        assert "Note to self" in task.prompt, (
            "PR author's own open threads are checked equally"
        )
        assert "Typo" not in task.prompt, "already resolved threads are skipped"

        progress = (await maria.get(f"/api/prs/{REPO}/42/progress")).json()
        [bob] = [r for r in progress["reviewers"] if r["login"] == "bob"]
        assert (bob["threads"], bob["resolved"], bob["fixed"], bob["addressed"]) == (
            2,
            1,
            1,
            1.0,
        )
        [author_row] = [
            r
            for r in progress["reviewers"]
            if r["login"] == (await h.forge.get_pr(REPO, 42)).author
        ]
        assert author_row["threads"] == 1
        assert [c["thread_id"] for c in author_row["comments"]] == ["T_self"]
        item = next(c for c in bob["comments"] if c["thread_id"] == "T_open")
        assert item["done"] and item["check"]["summary"] == (
            "Return early when the batch is empty"
        )
        assert item["excerpt"] == "Return early on an empty batch."
        assert item["url"].endswith("#discussion_r501")
        assert progress["threads"] == 3
        assert progress["fixed"] == 1 and progress["addressed"] == 2 / 3
        [row] = [r for r in (await maria.get("/api/prs")).json() if r["number"] == 42]
        assert row["progress"]["fixed"] == 1, "the list counts what the page counts"
        assert row["progress"]["addressed"] == progress["addressed"]
        assert row["progress"]["approval"] == progress["approval"]

        await maria.post(f"/api/prs/{REPO}/42/comment-check", json={})
        await h.settle()
        assert len(asked) == 1, "nothing changed since its check at this head"
        await maria.post(
            f"/api/prs/{REPO}/42/comment-check", json={"thread_ids": ["T_open"]}
        )
        await h.settle()
        assert len(asked) == 2, "a named comment is checked again"


async def test_the_periodic_check_skips_what_did_not_change(demo) -> None:
    h, app, asked = demo
    tick = Event(kind=EventKind.SCHEDULE_TICK, payload={"name": "comment_check"})
    await h.emit(tick)
    assert len(asked) == 1
    await h.emit(tick.model_copy(update={"id": "evt_soon"}))
    assert len(asked) == 1, "not due yet, and nothing to check"
    h.clock.advance(hours=5)
    await h.emit(tick.model_copy(update={"id": "evt_later"}))
    assert len(asked) == 1, "checked at this head already"

    pr = await h.forge.get_pr(REPO, 42)
    moved = pr.model_copy(update={"head_sha": "c" * 40})
    h.forge.put_pr(moved)
    await h.store.save_snapshot(moved)
    h.service.a.workspace.diff_text = "diff --git a/README.md b/README.md\n+docs\n"
    h.clock.advance(hours=5)
    await h.emit(tick.model_copy(update={"id": "evt_moved"}))
    assert len(asked) == 1, "the commented file did not change since its check"
    checks = await h.store.get_state(checks_key(REPO, 42))
    assert checks["T_open"]["head_sha"] == "c" * 40, "its result holds at the new head"
    assert checks["T_open"]["status"] == "addressed"

    # So the next scan has nothing to take up, and its places go to PRs that changed.
    h.clock.advance(hours=5)
    await h.emit(tick.model_copy(update={"id": "evt_after"}))
    [scan] = [
        j
        for j in await h.store.list_jobs(playbooks=["comment_scan"], limit=50)
        if j.key.endswith(":evt_after")
    ]
    assert scan.result == {"checked": [], "due": 0}


async def test_a_comment_is_resolved_by_the_person_who_presses_resolve(demo) -> None:
    h, app, _ = demo
    url = f"/api/prs/{REPO}/42/threads/T_open/resolve"
    async with _as(app, "walt") as walt:
        assert (await walt.post(url)).status_code == 403, "not theirs to resolve"
    async with _as(app, "maria") as maria:
        unsigned = await maria.post(url)
        assert unsigned.status_code == 403 and "sign in" in unsigned.json()["detail"]
        await h.service.a.user_tokens.set("maria", UserToken(token="t"))
        done = await maria.post(url)
        assert done.status_code == 200
        assert done.json()["status"] in ("queued", "intent", "executed"), done.text
    await h.settle()
    [write] = h.forge.writes_of("resolve_review_thread")
    assert write["thread_id"] == "T_open"
    record = next(
        r
        for r in await h.store.list_actions(repo=REPO, number=42)
        if r.action.kind == "thread.resolve"
    )
    assert record.post_as == "maria", "never as the service's account"


async def test_check_all_reads_every_named_comment_a_batch_at_a_time(demo) -> None:
    h, app, asked = demo
    pr = await h.forge.get_pr(REPO, 42)
    many = [
        ReviewThread(
            id=f"T_{i}",
            path="src/loader.py",
            line=1,
            comments=[ThreadComment(id=600 + i, author="bob", body=f"Point {i}")],
        )
        for i in range(25)
    ]
    pr = pr.model_copy(update={"threads": many})
    h.forge.put_pr(pr)
    await h.store.save_snapshot(pr)
    async with _as(app, "maria") as maria:
        await maria.post(
            f"/api/prs/{REPO}/42/comment-check",
            json={"thread_ids": [t.id for t in many]},
        )
        await h.settle()
    assert len(asked) == 2, "20 at a time, the profile's max_comments"
    assert "Point 19" in asked[0].prompt and "Point 20" not in asked[0].prompt
    assert "Point 24" in asked[1].prompt


async def test_resolve_all_resolves_what_the_person_may_and_names_the_rest(
    demo,
) -> None:
    h, app, _ = demo
    url = f"/api/prs/{REPO}/42/threads/resolve"
    ids = ["T_open", "T_done", "T_self", "T_gone"]
    await h.service.a.user_tokens.set("walt", UserToken(token="w"))
    async with _as(app, "walt") as walt:
        theirs = (await walt.post(url, json={"thread_ids": ["T_open"]})).json()
    assert theirs["resolved"] == 0
    assert "only maintainers" in theirs["skipped"][0]["reason"], "not walt's comment"
    async with _as(app, "maria") as maria:
        unsigned = await maria.post(url, json={"thread_ids": ids})
        assert unsigned.status_code == 403 and "sign in" in unsigned.json()["detail"]
        await h.service.a.user_tokens.set("maria", UserToken(token="t"))
        done = (await maria.post(url, json={"thread_ids": ids})).json()
    assert done["resolved"] == 2
    assert {s["thread_id"]: s["reason"] for s in done["skipped"]} == {
        "T_done": "already resolved",
        "T_gone": "no such review thread on this PR",
    }
    await h.settle()
    resolved = {w["thread_id"] for w in h.forge.writes_of("resolve_review_thread")}
    assert resolved == {"T_open", "T_self"}


async def test_large_unrelated_diff_does_not_truncate_commented_file(demo) -> None:
    """A base-branch merge producing >200 KB of unrelated diffs does not drop the
    commented file's diff."""
    h, app, asked = demo
    huge_unrelated = (
        "diff --git a/a_from_main.py b/a_from_main.py\n"
        + ("+" + "x" * 99 + "\n") * 2500
    )
    h.service.a.workspace.diff_text = huge_unrelated + DIFF
    async with _as(app, "maria") as maria:
        res = await maria.post(f"/api/prs/{REPO}/42/comment-check", json={})
        assert res.status_code == 200
    await h.settle()
    [task] = asked
    assert "+    if not batch: return []" in task.prompt
    assert "(this file did not change since the comment)" not in task.prompt
    assert "a_from_main.py" not in task.prompt


async def test_periodic_check_rechecks_unaddressed_comment_on_cross_file_change(
    demo,
) -> None:
    """An unaddressed comment is carried forward when no PR file changed (such as
    an unrelated base merge), re-checked when any PR file changed (picking up
    cross-file fixes), and re-checked when its previous head cannot be compared."""
    h, _, asked = demo
    verdict = ["partly"]

    def answer(task: AgentTask) -> dict[str, Any]:
        asked.append(task)
        return {
            "items": [
                {
                    "id": "c1",
                    "summary": "Return early when the batch is empty",
                    "status": verdict[0],
                    "reason": "still needs a test"
                    if verdict[0] != "addressed"
                    else "covered",
                },
                {
                    "id": "c2",
                    "summary": "Note to self",
                    "status": verdict[0],
                    "reason": "still needs a test"
                    if verdict[0] != "addressed"
                    else "covered",
                },
            ]
        }

    h.runner.on("comment_check", answer)
    tick = Event(kind=EventKind.SCHEDULE_TICK, payload={"name": "comment_check"})
    await h.emit(tick)
    assert len(asked) == 1

    # Unrelated base-branch change outside PR files: unaddressed comment carries.
    pr = await h.forge.get_pr(REPO, 42)
    head_b = "b" * 40
    h.forge.put_pr(pr.model_copy(update={"head_sha": head_b}))
    await h.store.save_snapshot(pr.model_copy(update={"head_sha": head_b}))
    h.service.a.workspace.diff_text = (
        "diff --git a/a_from_main.py b/a_from_main.py\n+x\n"
    )
    h.clock.advance(hours=5)
    await h.emit(tick.model_copy(update={"id": "evt_unrelated"}))
    assert len(asked) == 1
    checks = await h.store.get_state(checks_key(REPO, 42))
    assert checks["T_open"]["head_sha"] == head_b
    assert checks["T_open"]["status"] == "partly"

    # Another PR file changes (not T_open.path): unaddressed comment MUST re-check.
    verdict[0] = "addressed"
    head_c = "c" * 40
    h.forge.put_pr(pr.model_copy(update={"head_sha": head_c}))
    await h.store.save_snapshot(pr.model_copy(update={"head_sha": head_c}))
    h.service.a.workspace.diff_text = (
        "diff --git a/tests/test_loader.py b/tests/test_loader.py\n"
        "+def test_empty(): pass\n"
    )
    h.clock.advance(hours=5)
    await h.emit(tick.model_copy(update={"id": "evt_cross_file"}))
    assert len(asked) == 2
    assert "c1.other_changed_files" in asked[-1].prompt
    assert "tests/test_loader.py" in asked[-1].prompt
    assert "Judge only from what is given here" not in asked[-1].prompt
    checks = await h.store.get_state(checks_key(REPO, 42))
    assert checks["T_open"]["status"] == "addressed"

    # Unreachable previous head (e.g. force-pushed away): must re-check, not skip.
    head_d = "d" * 40
    h.forge.put_pr(pr.model_copy(update={"head_sha": head_d}))
    await h.store.save_snapshot(pr.model_copy(update={"head_sha": head_d}))
    h.service.a.workspace.diffs_by_range[(head_c, head_d)] = None
    h.clock.advance(hours=5)
    await h.emit(tick.model_copy(update={"id": "evt_unreachable"}))
    assert len(asked) == 3


async def test_outdated_deleted_and_large_files_give_checkout_guidance(demo) -> None:
    """Outdated threads (line=None), deleted files, and distant lines let the agent
    inspect the read-only checkout instead of stopping at an empty excerpt."""
    h, app, asked = demo
    pr = await h.forge.get_pr(REPO, 42)
    checkout = (
        h.service.a.workspace.root / f"{REPO.replace('/', '__')}-42-{pr.head_sha[:7]}"
    )
    (checkout / "src/small.py").write_text("line 1\nline 2\nline 3\n")
    (checkout / "src/big.py").write_text(
        "\n".join(f"row {i}" for i in range(80)) + "\n"
    )
    threads = [
        ReviewThread(
            id="T_deleted",
            path="src/old.py",
            line=None,
            is_outdated=True,
            comments=[
                ThreadComment(
                    id=701, author="bob", body="Remove dead code.", commit_sha="1" * 40
                )
            ],
        ),
        ReviewThread(
            id="T_small",
            path="src/small.py",
            line=None,
            is_outdated=True,
            comments=[
                ThreadComment(
                    id=702, author="bob", body="Check small file.", commit_sha="1" * 40
                )
            ],
        ),
        ReviewThread(
            id="T_big",
            path="src/big.py",
            line=None,
            is_outdated=True,
            comments=[
                ThreadComment(
                    id=703, author="bob", body="Check distant pin.", commit_sha="1" * 40
                )
            ],
        ),
    ]
    pr = pr.model_copy(update={"threads": threads})
    h.forge.put_pr(pr)
    await h.store.save_snapshot(pr)

    def answer_all(task: AgentTask) -> dict[str, Any]:
        asked.append(task)
        return {
            "items": [
                {"id": f"c{i}", "summary": f"Item {i}", "status": "addressed"}
                for i in (1, 2, 3)
            ]
        }

    h.runner.on("comment_check", answer_all)
    async with _as(app, "maria") as maria:
        res = await maria.post(f"/api/prs/{REPO}/42/comment-check", json={})
        assert res.status_code == 200
    await h.settle()
    [task] = asked
    assert task.mode == "read_only"
    assert "comment commit: 111111111111" in task.prompt
    assert "(the file is not at the head any more)" in task.prompt
    assert "    1  line 1" in task.prompt
    assert "lines shifted; 80 lines at head" in task.prompt
    assert "pr.files" in task.prompt and "pr.commits" in task.prompt
    assert "Judge only from what is given here" not in task.prompt
