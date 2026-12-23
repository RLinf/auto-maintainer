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

"""Reading a review in the dashboard's language: a translation for the reader only,
kept per text and language; what is posted does not change."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.testing.demo import build_demo
from auto_maintainer.web.app import create_app

REPO = "acme/widget"


@pytest.fixture
async def demo(tmp_path: Path):
    h = await build_demo(tmp_path)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    yield h, app
    await h.close()


@contextlib.asynccontextmanager
async def _as(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(f"/auth/dev?login={login}")
        client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


async def test_a_review_draft_is_translated_for_reading_only(demo) -> None:
    h, app = demo
    async with _as(app, "maria") as maria:
        await maria.post("/api/reviews", json={"prs": [{"repo": REPO, "number": 42}]})
        await h.settle()
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
        ]
        action_id = draft["action_id"]
        before = (await h.store.get_action(action_id)).action.payload  # type: ignore[union-attr]
        url = f"/api/actions/{action_id}/translate"
        out = (await maria.post(url, json={"to": "zh"})).json()
        assert out["body"].startswith("*(中文)*") and not out["cached"]
        assert len(out["comments"]) == len(before.get("comments") or [])
        [task] = [t for t in h.runner.tasks if t.kind == "translate"]
        assert task.untrusted_input and task.mode == "read_only"
        assert "into Simplified Chinese" in task.prompt
        assert before["body"][:80] in task.prompt
        again = (await maria.post(url, json={"to": "zh"})).json()
        assert again["cached"] and again["body"] == out["body"]
        assert len([t for t in h.runner.tasks if t.kind == "translate"]) == 1
        assert (await maria.post(url, json={"to": "fr"})).status_code == 422
        after = (await h.store.get_action(action_id)).action.payload  # type: ignore[union-attr]
        assert after == before, "what is posted stays as it is"
    async with _as(app, "eve") as eve:
        assert (await eve.post(url, json={"to": "zh"})).status_code == 403


async def test_review_draft_is_pretranslated_when_internal_language_differs(
    demo,
) -> None:
    """When a repository's internal language (e.g. zh) differs from its public
    language (en), review generation warms the SQLite translation cache before
    finishing so opening the review hits the cache immediately."""
    h, app = demo
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    profile.languages.internal = "zh"

    async with _as(app, "maria") as maria:
        await maria.post("/api/reviews", json={"prs": [{"repo": REPO, "number": 42}]})
        await h.settle()

        # Pre-translation ran during the review job before completion!
        tr_tasks = [t for t in h.runner.tasks if t.kind == "translate"]
        assert len(tr_tasks) == 1
        assert "into Simplified Chinese" in tr_tasks[0].prompt

        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
        ]
        action_id = draft["action_id"]
        before = (await h.store.get_action(action_id)).action.payload  # type: ignore[union-attr]

        # First browser request hits SQLite cache immediately (0 extra agent calls!)
        out = (
            await maria.post(f"/api/actions/{action_id}/translate", json={"to": "zh"})
        ).json()
        assert out["cached"] is True
        assert out["body"].startswith("*(中文)*")
        assert len(out["comments"]) == len(before.get("comments") or [])
        assert len([t for t in h.runner.tasks if t.kind == "translate"]) == 1
        # Draft payload itself stays untouched in English (public language)
        after = (await h.store.get_action(action_id)).action.payload  # type: ignore[union-attr]
        assert after == before


async def test_pretranslation_failure_never_blocks_review_draft(demo) -> None:
    """If the translation agent fails during pre-translation, the review draft is
    still produced and stored cleanly."""
    from auto_maintainer.domain.agents import AgentResult, TaskKind

    h, app = demo
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    profile.languages.internal = "zh"

    h.runner.on(
        TaskKind.TRANSLATE,
        lambda _task: AgentResult(runtime="fake", ok=False, error="transient failure"),
    )

    async with _as(app, "maria") as maria:
        await maria.post("/api/reviews", json={"prs": [{"repo": REPO, "number": 42}]})
        await h.settle()
        drafts = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
        ]
        assert len(drafts) == 1


async def test_background_pretranslation_does_not_block_review_job_and_dedups(
    demo,
) -> None:
    """Review jobs finish and create their proposal immediately without waiting on
    pre-translation; a reader opening the draft while background translation is in
    flight shares that single translation run."""
    import asyncio

    from auto_maintainer.domain.agents import AgentResult, TaskKind
    from auto_maintainer.playbooks.translate import drain_pretranslations

    h, app = demo
    profile = await h.service.profiles.active(REPO)
    assert profile is not None
    profile.languages.internal = "zh"

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_translate(task):
        started.set()
        await release.wait()
        return AgentResult(
            runtime="fake",
            ok=True,
            structured={
                "body": "*(中文)* 慢速后台翻译结果",
                "comments": ["*(中文)* 行内评论"],
            },
        )

    h.runner.on(TaskKind.TRANSLATE, slow_translate)

    async with _as(app, "maria") as maria:
        await maria.post("/api/reviews", json={"prs": [{"repo": REPO, "number": 42}]})
        # Run engine & actuator WITHOUT draining background pre-translations:
        # the review job must already be DONE and the proposal must already exist!
        await h.service.bus.drain()
        await h.service.engine.run_until_idle()
        await h.service.actuator.drain()
        await asyncio.wait_for(started.wait(), timeout=2.0)

        review_jobs = [j for j in await h.store.list_jobs() if j.playbook == "review"]
        assert review_jobs and review_jobs[-1].status == "done"
        [draft] = [
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
        ]
        action_id = draft["action_id"]

        # Browser requests translation while background pre-translation is still in flight:
        # it attaches to the same in-flight task (no second translate call!).
        req = asyncio.create_task(
            maria.post(f"/api/actions/{action_id}/translate", json={"to": "zh"})
        )
        await asyncio.sleep(0.05)
        release.set()
        resp = await req
        assert resp.status_code == 200
        assert resp.json()["body"] == "*(中文)* 慢速后台翻译结果"
        await drain_pretranslations()
        assert len([t for t in h.runner.tasks if t.kind == "translate"]) == 1


async def test_long_review_translation_splits_body_and_comment_batches_in_parallel(
    demo,
) -> None:
    """Large reviews (>10,000 chars with inline comments) translate the main body
    and inline-comment batches in parallel to prevent output truncation."""
    from auto_maintainer.domain.agents import AgentResult, TaskKind
    from auto_maintainer.playbooks.translate import translate_texts_core

    h, _app = demo
    calls: list[tuple[str, int]] = []

    def handler(task):
        has_body = "Detailed review finding explanation" in task.prompt
        import re

        m = re.search(r"There are (\d+) inline comments", task.prompt)
        count = int(m.group(1)) if m else 0
        calls.append(("body" if count == 0 and has_body else "comments", count))
        if count == 0:
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={"body": "*(中文)* 完整正文翻译", "comments": []},
            )
        # Echo translated versions of each inline comment in the batch in order.
        markers = re.findall(r"\[(\d+)\]\n(Comment #\d+[^\n]*)", task.prompt)
        return AgentResult(
            runtime="fake",
            ok=True,
            structured={
                "body": "",
                "comments": [f"*(中文)* {text}" for _, text in markers],
            },
        )

    h.runner.on(TaskKind.TRANSLATE, handler)

    long_body = ("Detailed review finding explanation in English.\n" * 240).strip()
    comments = [f"Comment #{i + 1}: check edge case {i + 1}." for i in range(8)]
    assert len(long_body) > 10_000

    route = h.service.settings.routing["translate"]
    out = await translate_texts_core(
        h.store,
        h.runner,
        route,
        h.service.settings.scratch_dir,
        repo=REPO,
        number=42,
        body=long_body,
        comments=comments,
        to="zh",
        cache_scope="act-long",
    )
    assert out["body"] == "*(中文)* 完整正文翻译"
    assert out["comments"] == [f"*(中文)* {c}" for c in comments]
    assert sorted(calls) == [("body", 0), ("comments", 2), ("comments", 6)]

    # Second call hits SQLite cache with 0 extra translate runs.
    again = await translate_texts_core(
        h.store,
        h.runner,
        route,
        h.service.settings.scratch_dir,
        repo=REPO,
        number=42,
        body=long_body,
        comments=comments,
        to="zh",
        cache_scope="act-long",
    )
    assert again["cached"] is True
    assert again["comments"] == out["comments"]
    assert len(calls) == 3
