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

"""Tests for default user-language display of reviews/comments and independent
posting language selection (defaulting to the repository's public language)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from auto_maintainer.domain.actions import (
    ActionKind,
    InlineComment,
    IssueCommentPayload,
    ReviewPostPayload,
    make_action,
)
from auto_maintainer.domain.agents import AgentResult, TaskKind
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

REPO = "acme/widget"


@contextlib.asynccontextmanager
async def _client(app, login: str = "maria") -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as c:
        await c.get(f"/auth/dev?login={login}")
        c.headers["x-am-csrf"] = c.cookies.get("am_csrf") or ""
        yield c


@pytest.mark.asyncio
async def test_user_language_prefs_defaults_and_roundtrip(tmp_path: Path) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with _client(app, "maria") as c:
            me0 = await c.get("/api/me")
            assert me0.status_code == 200
            assert me0.json()["language_prefs"] == {
                "display_in_user_language": True,
                "post_language": "repo",
            }

            g0 = await c.get("/api/me/language-prefs")
            assert g0.status_code == 200
            assert g0.json() == {
                "display_in_user_language": True,
                "post_language": "repo",
            }

            p1 = await c.put(
                "/api/me/language-prefs",
                json={"display_in_user_language": False, "post_language": "zh"},
            )
            assert p1.status_code == 200, p1.text
            assert p1.json() == {
                "display_in_user_language": False,
                "post_language": "zh",
            }

            me1 = await c.get("/api/me")
            assert me1.json()["language_prefs"] == {
                "display_in_user_language": False,
                "post_language": "zh",
            }
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_translate_short_circuit_and_caching_for_reviews_and_comments(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        pr = make_pr(number=42, title="feat: buffer pool", author="alice")
        h.forge.prs[(REPO, 42)] = pr
        await h.store.save_snapshot(pr)

        review_act = make_action(
            ActionKind.REVIEW_POST,
            REPO,
            ReviewPostPayload(
                body="The buffer pool leaks descriptors when an exception occurs.",
                comments=[
                    InlineComment(
                        path="src/pool.py",
                        line=12,
                        body="Close the file handle inside a finally block.",
                    )
                ],
            ),
            number=42,
            head_sha=pr.head_sha,
            discriminator="rev-1",
        )
        await h.service.pipeline.submit(review_act, force_propose=True)

        issue_act = make_action(
            ActionKind.ISSUE_COMMENT,
            REPO,
            IssueCommentPayload(body="Thanks for reporting this crash on startup."),
            number=7,
            discriminator="iss-7",
        )
        await h.service.pipeline.submit(issue_act, force_propose=True)

        calls = 0

        def _translate(task):
            nonlocal calls
            calls += 1
            if "buffer pool" in task.prompt:
                return AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "body": "发生异常时缓冲池会泄漏文件描述符。",
                        "comments": ["请在 finally 块中关闭文件句柄。"],
                    },
                )
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "body": "感谢反馈启动崩溃问题。",
                    "comments": [],
                },
            )

        h.runner.on(TaskKind.TRANSLATE, _translate)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        async with _client(app, "maria") as c:
            # Translating English review into English short-circuits with 0 LLM calls
            same = await c.post(
                f"/api/actions/{review_act.id}/translate", json={"to": "en"}
            )
            assert same.status_code == 200, same.text
            assert same.json()["unchanged"] is True
            assert calls == 0

            # Translating English review into Chinese invokes the agent once, then caches
            zh1 = await c.post(
                f"/api/actions/{review_act.id}/translate", json={"to": "zh"}
            )
            assert zh1.status_code == 200, zh1.text
            assert zh1.json()["cached"] is False
            assert "缓冲池" in zh1.json()["body"]
            assert zh1.json()["comments"] == ["请在 finally 块中关闭文件句柄。"]
            assert calls == 1

            zh2 = await c.post(
                f"/api/actions/{review_act.id}/translate", json={"to": "zh"}
            )
            assert zh2.status_code == 200
            assert zh2.json()["cached"] is True
            assert calls == 1

            # Issue comments are also translatable
            iss_zh = await c.post(
                f"/api/actions/{issue_act.id}/translate", json={"to": "zh"}
            )
            assert iss_zh.status_code == 200, iss_zh.text
            assert "启动崩溃" in iss_zh.json()["body"]
            assert calls == 2
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_independent_post_language_on_approve_and_leak_guard(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        layer={"policy": {"review.post": {"level": "propose"}}},
    )
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        pr1 = make_pr(number=10, title="feat: cache layer", author="alice")
        pr2 = make_pr(number=11, title="fix: race condition", author="alice")
        pr3 = make_pr(number=12, title="refactor: scheduler", author="alice")
        for pr in (pr1, pr2, pr3):
            h.forge.prs[(REPO, pr.number)] = pr
            await h.store.save_snapshot(pr)

        # Draft 1: English draft, approved with post_language="zh" (reusing cached zh display)
        act1 = make_action(
            ActionKind.REVIEW_POST,
            REPO,
            ReviewPostPayload(
                body="Cache invalidation misses the secondary index.",
                comments=[
                    InlineComment(
                        path="cache.py",
                        line=5,
                        body="Evict the secondary index key here.",
                    )
                ],
            ),
            number=10,
            head_sha=pr1.head_sha,
            discriminator="r10",
        )
        await h.service.pipeline.submit(act1, force_propose=True)
        prop1 = await h.store.proposal_for_action(act1.id)
        assert prop1 is not None

        # Draft 2: English draft, user edits in Chinese, approved with post_language="repo" (en)
        act2 = make_action(
            ActionKind.REVIEW_POST,
            REPO,
            ReviewPostPayload(
                body="Initial English draft.",
                comments=[],
            ),
            number=11,
            head_sha=pr2.head_sha,
            discriminator="r11",
        )
        await h.service.pipeline.submit(act2, force_propose=True)
        prop2 = await h.store.proposal_for_action(act2.id)
        assert prop2 is not None

        # Draft 3: Chinese post_language MUST still enforce leak guard (secrets/scores/mentions)
        act3 = make_action(
            ActionKind.REVIEW_POST,
            REPO,
            ReviewPostPayload(
                body="请检查令牌 ghp_123456789012345678901234567890123456 是否泄露。",
                comments=[],
            ),
            number=12,
            head_sha=pr3.head_sha,
            discriminator="r12",
        )
        await h.service.pipeline.submit(act3, force_propose=True)
        prop3 = await h.store.proposal_for_action(act3.id)
        assert prop3 is not None

        translate_calls = 0

        def _translate(task):
            nonlocal translate_calls
            translate_calls += 1
            if "Simplified Chinese" in task.prompt:
                return AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "body": "缓存失效逻辑遗漏了二级索引。",
                        "comments": ["请在此处同时清理二级索引键。"],
                    },
                )
            return AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "body": "Lock acquisition order can deadlock under concurrent writes.",
                    "comments": [],
                },
            )

        h.runner.on(TaskKind.TRANSLATE, _translate)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        async with _client(app, "maria") as c:
            # Proposal listing includes repo public_language ("en")
            plist = await c.get("/api/proposals")
            assert plist.status_code == 200
            by_id = {p["id"]: p for p in plist.json()}
            assert by_id[prop1.id]["public_language"] == "en"

            # 1. Warm display translation in Chinese, then approve with post_language="zh"
            tr1 = await c.post(f"/api/actions/{act1.id}/translate", json={"to": "zh"})
            assert tr1.status_code == 200
            assert translate_calls == 1

            ap1 = await c.post(
                f"/api/proposals/{prop1.id}/approve",
                json={"post_language": "zh"},
            )
            assert ap1.status_code == 200, ap1.text
            # Reused cached Chinese translation (no second LLM call!)
            assert translate_calls == 1
            await h.settle()
            rec1 = await h.store.get_action(act1.id)
            assert rec1 is not None
            assert rec1.status == "executed", rec1.error
            assert "二级索引" in rec1.action.payload["body"]
            assert rec1.action.payload["post_language"] == "zh"
            posted1 = h.forge.prs[(REPO, 10)].reviews
            assert posted1 and "二级索引" in posted1[-1].body

            # 2. User edits draft in Chinese, approves with post_language="repo" (en) -> translates to en!
            ap2 = await c.post(
                f"/api/proposals/{prop2.id}/approve",
                json={
                    "payload": {
                        **act2.payload,
                        "body": "并发写入时加锁顺序可能导致死锁。",
                    },
                    "post_language": "repo",
                },
            )
            assert ap2.status_code == 200, ap2.text
            assert translate_calls == 2
            await h.settle()
            rec2 = await h.store.get_action(act2.id)
            assert rec2 is not None
            assert rec2.status == "executed", rec2.error
            assert "deadlock" in rec2.action.payload["body"].lower()
            posted2 = h.forge.prs[(REPO, 11)].reviews
            assert posted2 and "deadlock" in posted2[-1].body.lower()

            # 3. Leak guard STILL blocks internal priority tiers even when post_language="zh"!
            ap3 = await c.post(
                f"/api/proposals/{prop3.id}/approve",
                json={"post_language": "zh"},
            )
            assert ap3.status_code == 200, ap3.text
            await h.settle()
            rec3 = await h.store.get_action(act3.id)
            assert rec3 is not None
            assert rec3.status != "executed"
            assert not h.forge.prs[(REPO, 12)].reviews
    finally:
        await h.close()
