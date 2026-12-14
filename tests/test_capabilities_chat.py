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

"""Tests for the self-describing dashboard capability catalog (/api/capabilities),
universal permission-faithful ``api_call`` execution in Web Chat and Feishu Bot,
and instant in-Feishu proposal/memory-change approvals."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from auto_maintainer.domain.actions import (
    ActionKind,
    CodeUpdatePayload,
    ReviewPostPayload,
    make_action,
)
from auto_maintainer.domain.agents import AgentResult, TaskKind
from auto_maintainer.domain.dispatch import MemberDispatchProfile
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app
from auto_maintainer.web.feishu_access import invalidate_feishu_group_cache
from auto_maintainer.web.feishu_bot import handle_feishu_message

REPO = "acme/widget"
CODE_REPO = "acme/auto-maintainer"
CHAT_ID = "oc_cap_team"


@contextlib.asynccontextmanager
async def _client(app, login: str = "maria") -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as c:
        await c.get(f"/auth/dev?login={login}")
        c.headers["x-am-csrf"] = c.cookies.get("am_csrf") or ""
        yield c


async def _wait_for_assistant(
    c: httpx.AsyncClient, thread_id: str, min_count: int = 1
) -> list[dict]:
    for _ in range(100):
        r = await c.get(f"/api/chat/threads/{thread_id}/messages")
        assert r.status_code == 200
        msgs = r.json()
        assistants = [m for m in msgs if m["role"] == "assistant"]
        if len(assistants) >= min_count:
            return msgs
        await asyncio.sleep(0.03)
    raise AssertionError("timed out waiting for assistant reply")


@pytest.mark.asyncio
async def test_capabilities_catalog_introspection_bilingual_search_and_isolation(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.service.settings.code_repo = CODE_REPO
        h.service.settings.owner = "maria"
        h.forge.set_permission(CODE_REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "outsider", Permission.ADMIN)
        h.feishu.app_configured = True
        h.feishu.chat_members[CHAT_ID] = [{"open_id": "ou_maria", "name": "Maria"}]
        await h.store.set_state(
            "feishu_known_chats",
            [{"chat_id": CHAT_ID, "last_seen_at": "2026-12-13T00:00:00Z"}],
        )
        invalidate_feishu_group_cache(h.store)

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # 1. Owner sees full capability catalog with extracted Pydantic body schemas
        async with _client(app, "maria") as c:
            all_r = await c.get("/api/capabilities")
            assert all_r.status_code == 200
            caps = all_r.json()["capabilities"]
            paths = {item["path"] for item in caps}

            assert "/api/proposals/{proposal_id}/approve" in paths
            assert "/api/me/language-prefs" in paths
            assert "/api/repos/{repo:path}/pause" in paths
            assert "/api/repos/{repo:path}/scrum/feishu/push" in paths

            # Forbidden/secret/recursive routes are NEVER exposed
            for forbidden in (
                "/api/settings/secrets/{name}",
                "/api/me/providers/{provider_id}",
                "/api/chat/threads",
                "/api/agent-logins/{login_id}",
            ):
                assert forbidden not in paths

            # Approve endpoint exposes extracted Pydantic body fields
            approve_cap = next(
                x for x in caps if x["path"] == "/api/proposals/{proposal_id}/approve"
            )
            assert approve_cap["method"] == "POST"
            assert "as_me" in approve_cap["body"]
            assert "post_language" in approve_cap["body"]

            # Chinese keyword search works
            zh_q = await c.get("/api/capabilities", params={"q": "审批"})
            assert zh_q.status_code == 200
            zh_paths = {x["path"] for x in zh_q.json()["capabilities"]}
            assert "/api/proposals/{proposal_id}/approve" in zh_paths

            lang_q = await c.get("/api/capabilities", params={"q": "语言"})
            assert "/api/me/language-prefs" in {
                x["path"] for x in lang_q.json()["capabilities"]
            }

        # 2. Non-Feishu user does NOT see Feishu/Scrum/Mainline capabilities
        async with _client(app, "outsider") as c_out:
            out_r = await c_out.get("/api/capabilities")
            assert out_r.status_code == 200
            out_paths = {x["path"] for x in out_r.json()["capabilities"]}
            assert "/api/proposals/{proposal_id}/approve" in out_paths
            assert "/api/repos/{repo:path}/scrum/feishu/push" not in out_paths
            assert "/api/repos/{repo:path}/mainlines" not in out_paths
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_web_chat_api_call_executes_permitted_actions_and_enforces_security(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        code_repo=CODE_REPO,
        layer={
            "policy": {
                "review.post": {"level": "propose"},
                "comment.upsert": {"level": "propose"},
            }
        },
    )
    try:
        h.service.settings.code_repo = CODE_REPO
        h.service.settings.owner = "maria"
        h.forge.set_permission(CODE_REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "alice", Permission.WRITE)
        h.feishu.app_configured = True
        h.feishu.chat_members[CHAT_ID] = [{"open_id": "ou_maria", "name": "Maria"}]
        await h.store.set_state(
            "feishu_known_chats",
            [{"chat_id": CHAT_ID, "last_seen_at": "2026-12-13T00:00:00Z"}],
        )
        invalidate_feishu_group_cache(h.store)

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        seen_prompts: list[str] = []

        # 1. Maintainer maria updates language prefs & pauses repo via api_call in Web Chat
        h.runner.on(
            TaskKind.CHAT,
            lambda task: (
                seen_prompts.append(task.prompt),
                AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "reply": "好的，已为你更新语言偏好并暂停仓库自动任务。",
                        "proposals": [
                            {
                                "kind": "api_call",
                                "method": "PUT",
                                "path": "/api/me/language-prefs",
                                "payload": {
                                    "display_in_user_language": True,
                                    "post_language": "zh",
                                },
                            },
                            {
                                "kind": "api_call",
                                "method": "POST",
                                "path": f"/api/repos/{REPO}/pause",
                                "payload": {"reason": "maintenance window"},
                            },
                        ],
                    },
                ),
            )[1],
        )
        async with _client(app, "maria") as c:
            th = (
                await c.post("/api/chat/threads", json={"repo": REPO, "title": "Ops"})
            ).json()
            post_r = await c.post(
                f"/api/chat/threads/{th['id']}/messages",
                json={"text": "把我的发布语言设为中文，并暂停 acme/widget"},
            )
            assert post_r.status_code == 200, post_r.text
            msgs = await _wait_for_assistant(c, th["id"])
            reply_text = msgs[-1]["text"]
            assert "✓ Executed `PUT /api/me/language-prefs`" in reply_text
            assert f"✓ Executed `POST /api/repos/{REPO}/pause`" in reply_text

            # Action-first prompt contract is present
            assert seen_prompts
            assert "ACTION-FIRST FULL DASHBOARD CAPABILITY" in seen_prompts[0]
            assert "/api/capabilities" in seen_prompts[0]

            # Real state changed on the server!
            prefs = (await c.get("/api/me/language-prefs")).json()
            assert prefs["post_language"] == "zh"
            assert await h.service.pipeline.paused(REPO) is True

        # 2. Non-maintainer alice (not in Feishu group either) tries privileged + forbidden + secret calls:
        #    every single one is properly blocked!
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "尝试执行操作。",
                    "proposals": [
                        # 403 from real route ConfigGate (WRITE cannot pause repo)
                        {
                            "kind": "api_call",
                            "method": "POST",
                            "path": f"/api/repos/{REPO}/resume",
                            "payload": {},
                        },
                        # 403 from Feishu access gate
                        {
                            "kind": "api_call",
                            "method": "POST",
                            "path": f"/api/repos/{REPO}/scrum/feishu/push",
                            "payload": {},
                        },
                        # Hard-blocked secret route
                        {
                            "kind": "api_call",
                            "method": "PUT",
                            "path": "/api/settings/secrets/OPENAI_API_KEY",
                            "payload": {"value": "dummy"},
                        },
                        # Hard-blocked secret in payload
                        {
                            "kind": "api_call",
                            "method": "PUT",
                            "path": "/api/me/alias",
                            "payload": {
                                "alias": "ghp_123456789012345678901234567890123456"
                            },
                        },
                    ],
                },
            ),
        )
        async with _client(app, "alice") as ca:
            th2 = (
                await ca.post(
                    "/api/chat/threads", json={"repo": REPO, "title": "Denied"}
                )
            ).json()
            await ca.post(
                f"/api/chat/threads/{th2['id']}/messages",
                json={"text": "试试恢复仓库和推送飞书"},
            )
            msgs2 = await _wait_for_assistant(ca, th2["id"])
            txt = msgs2[-1]["text"]
            assert "Permission denied (POST /api/repos/acme/widget/resume)" in txt
            assert (
                "Permission denied (POST /api/repos/acme/widget/scrum/feishu/push)"
                in txt
            )
            assert "Blocked `PUT /api/settings/secrets/OPENAI_API_KEY`" in txt
            assert "Blocked `PUT /api/me/alias`" in txt
            # Repo is STILL paused!
            assert await h.service.pipeline.paused(REPO) is True
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_bot_api_call_and_instant_proposal_approval(
    tmp_path: Path,
) -> None:
    h = await Harness.create(
        tmp_path,
        code_repo=CODE_REPO,
        layer={
            "policy": {
                "review.post": {"level": "propose"},
                "comment.upsert": {"level": "propose"},
            }
        },
    )
    try:
        h.service.settings.code_repo = CODE_REPO
        h.service.settings.owner = "maria"
        h.service.settings.base_url = "https://am.example.com"
        h.forge.set_permission(CODE_REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        h.feishu.bot_open_id = "ou_bot"
        h.feishu.chat_members[CHAT_ID] = [{"open_id": "ou_maria", "name": "Maria"}]
        await h.store.set_state(
            "feishu_known_chats",
            [{"chat_id": CHAT_ID, "last_seen_at": "2026-12-13T00:00:00Z"}],
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        invalidate_feishu_group_cache(h.store)

        pr = make_pr(number=77, title="feat: fast path", author="alice")
        h.forge.prs[(REPO, 77)] = pr
        await h.store.save_snapshot(pr)

        # Create a pending review proposal
        rev = make_action(
            ActionKind.REVIEW_POST,
            REPO,
            ReviewPostPayload(body="Looks clean overall; minor nit on logging."),
            number=77,
            head_sha=pr.head_sha,
            discriminator="feishu-rev-77",
        )
        await h.service.pipeline.submit(rev, force_propose=True)
        prop = await h.store.proposal_for_action(rev.id)
        assert prop is not None

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        seen_feishu_prompts: list[str] = []

        # 1. Agent approves the pending proposal directly via api_call from Feishu DM
        h.runner.on(
            TaskKind.CHAT,
            lambda task: (
                seen_feishu_prompts.append(task.prompt),
                AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "reply": f"已为你批准并发布 PR #77 的审阅草稿 `{prop.id}`。",
                        "proposals": [
                            {
                                "kind": "api_call",
                                "method": "POST",
                                "path": f"/api/proposals/{prop.id}/approve",
                                "payload": {"post_language": "repo"},
                            }
                        ],
                    },
                ),
            )[1],
        )
        r1 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_1",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text=f"把 PR #77 的评审草稿 {prop.id} 直接批准发出去",
            chat_type="p2p",
        )
        assert r1["ok"] is True
        assert seen_feishu_prompts
        assert "ACTION-FIRST FULL DASHBOARD CAPABILITY" in seen_feishu_prompts[0]
        await h.settle()
        updated_prop = await h.store.get_proposal(prop.id)
        assert updated_prop is not None and updated_prop.state in (
            "approved",
            "executed",
        )
        assert h.forge.prs[(REPO, 77)].reviews

        # 2. Agent creates a comment proposal in Feishu, then user replies "批准" ->
        #    instant in-Feishu approval (0 LLM calls!) without opening the web UI!
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "已起草一条 PR #77 评论，回复「批准」即可发布。",
                    "proposals": [
                        {
                            "kind": "comment",
                            "repo": REPO,
                            "number": 77,
                            "body": "LGTM, ready to merge once CI is green.",
                        }
                    ],
                },
            ),
        )
        r2 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_2",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text="帮我在 PR #77 留一条评论说 LGTM",
            chat_type="p2p",
        )
        assert r2["ok"] is True
        assert r2["proposals"]
        comment_prop_id = r2["proposals"][0]

        # Ensure replying "批准" runs with ZERO LLM calls
        llm_called = False

        def _should_not_run(_task):
            nonlocal llm_called
            llm_called = True
            return AgentResult(runtime="fake", ok=True, structured={"reply": "oops"})

        h.runner.on(TaskKind.CHAT, _should_not_run)
        r3 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_3",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text="批准",
            chat_type="p2p",
        )
        assert r3["ok"] is True
        assert llm_called is False
        assert comment_prop_id in r3["decided"]
        cp = await h.store.get_proposal(comment_prop_id)
        assert cp is not None and cp.state in ("approved", "executed")

        # 3. Approving a service-only code.update proposal via api_call with as_me=True
        #    automatically clears invalid as_me=True and succeeds instead of HTTP 409!
        svc_pr = make_pr(
            repo=CODE_REPO,
            number=95,
            title="feat(jobs): pause and resume",
            author="maria",
            head_ref="am/self/pause-jobs",
            head_repo=CODE_REPO,
        )
        h.forge.prs[(CODE_REPO, 95)] = svc_pr
        await h.store.save_snapshot(svc_pr)
        cu_act = make_action(
            ActionKind.CODE_UPDATE,
            CODE_REPO,
            CodeUpdatePayload(
                base_sha=svc_pr.head_sha,
                title="fix(self): fix failing CI on #95",
                patch="diff --git a/a.py b/a.py\n",
                files=["a.py"],
                requested_by="maria",
            ),
            number=95,
            head_sha=svc_pr.head_sha,
            discriminator="cu-95",
        )
        cu_act.draft_for = "maria"
        await h.service.pipeline.submit(cu_act, force_propose=True)
        cu_prop = await h.store.proposal_for_action(cu_act.id)
        assert cu_prop is not None

        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": f"已为你批准推送 #95 的 CI 修复 `{cu_prop.id}`。",
                    "proposals": [
                        {
                            "kind": "api_call",
                            "method": "POST",
                            "path": f"/api/proposals/{cu_prop.id}/approve",
                            "payload": {"as_me": True},
                        }
                    ],
                },
            ),
        )
        r4 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_4",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text="把 #95 的 CI 修复提交上去",
            chat_type="p2p",
        )
        assert r4["ok"] is True
        assert "HTTP 409" not in r4.get("reply", "")
        cu_after = await h.store.get_proposal(cu_prop.id)
        assert cu_after is not None and cu_after.state in ("approved", "executed")
    finally:
        await h.close()
