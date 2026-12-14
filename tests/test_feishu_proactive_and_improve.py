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

"""Tests for:
1. Multiple concurrent self-improvement proposals, sequential execution, and
   in-Feishu approval (both instant chat commands and interactive card callbacks).
2. Proactive Feishu DM notifications (review done, self-improve PR opened/failed,
   agent questions, merge done, action failed, missing scopes).
3. Per-user Feishu identity association & notification preferences API
   (/api/settings/feishu/me + /test) and preference enforcement.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from auto_maintainer.domain.actions import (
    ActionKind,
    CodePrPayload,
    Provenance,
    make_action,
)
from auto_maintainer.domain.agents import AgentResult, TaskKind
from auto_maintainer.domain.dispatch import MemberDispatchProfile
from auto_maintainer.domain.events import Event, EventKind
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.records import (
    ActionRecord,
    ActionStatus,
    Job,
    JobStatus,
    PrAssignee,
)
from auto_maintainer.domain.settings import ServiceConfig
from auto_maintainer.playbooks.self_improve import SelfImprove
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app
from auto_maintainer.web.feishu_bot import handle_feishu_message

REPO = "acme/widget"


@contextlib.asynccontextmanager
async def _client(app: Any, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        r = await client.get(f"/auth/dev?login={login}")
        assert r.status_code == 303
        csrf = client.cookies.get("am_csrf", "")
        client.headers["X-AM-CSRF"] = csrf
        yield client


@pytest.mark.asyncio
async def test_multi_improve_in_feishu_approval_and_sequential_queue(
    tmp_path: Path,
) -> None:
    """Users can submit multiple improve requests without blocking/overwriting,
    approve them directly in Feishu (via card button or reply command), and
    SelfImprove executes them sequentially via Wait."""
    h = await Harness.create(tmp_path)
    try:
        h.service.settings.code_repo = REPO
        h.service.info.code_repo = REPO
        h.service.settings.base_url = "https://am.example.com"
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        h.feishu.webhook_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )

        # Turn 1: agent proposes TWO improve requests at once (neither dropped!)
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "已为你起草两项改进请求。",
                    "proposals": [
                        {"kind": "improve", "request": "改进 A：首页增加快捷筛选"},
                        {"kind": "improve", "request": "改进 B：优化移动端卡片间距"},
                    ],
                },
            ),
        )
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        r1 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_imp_1",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text="帮我同时提两个改进：首页筛选和移动端间距",
            chat_type="p2p",
        )
        assert r1["ok"] is True
        assert len(r1["requests"]) == 2
        req_id_1 = r1["requests"][0]["id"]
        req_id_2 = r1["requests"][1]["id"]
        assert req_id_1 != req_id_2

        # Feishu reply card contains interactive approve/decline buttons
        last_card = h.feishu.replied_messages[-1][1]
        action_blocks = [
            el for el in last_card["elements"] if el.get("tag") == "action"
        ]
        assert len(action_blocks) == 1
        assert len(action_blocks[0]["actions"]) == 4  # 2 approve + 2 decline

        # Turn 2: submit a THIRD improve while #1 and #2 are still pending (not blocked!)
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "已追加第三项改进请求。",
                    "proposals": [
                        {"kind": "improve", "request": "改进 C：增加快捷键提示"},
                    ],
                },
            ),
        )
        r2 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_imp_2",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text="再加一个改进：快捷键提示",
            chat_type="p2p",
        )
        assert r2["ok"] is True
        assert len(r2["requests"]) == 1
        req_id_3 = r2["requests"][0]["id"]

        # Approve #1 directly via Feishu interactive card callback (card.action.trigger)
        published_events: list[Event] = []
        orig_publish = h.service.bus.publish

        async def _spy_publish(ev: Event) -> None:
            published_events.append(ev)
            await orig_publish(ev)

        h.service.bus.publish = _spy_publish  # type: ignore[method-assign]

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            cb = await client.post(
                "/webhooks/feishu",
                json={
                    "header": {"event_type": "card.action.trigger"},
                    "event": {
                        "operator": {"open_id": "ou_maria"},
                        "action": {
                            "value": {
                                "am_action": "decide_request",
                                "thread_id": r1["thread_id"],
                                "request_id": req_id_1,
                                "decision": "approve",
                            }
                        },
                    },
                },
            )
            assert cb.status_code == 200
            assert cb.json()["toast"]["type"] == "success"

        # Approve remaining (#2 and #3) via instant Feishu chat command ("全部批准")
        # without invoking the LLM!
        llm_calls = 0

        def _should_not_call(task: Any) -> AgentResult:
            nonlocal llm_calls
            llm_calls += 1
            return AgentResult(runtime="fake", ok=True, structured={"reply": "x"})

        h.runner.on(TaskKind.CHAT, _should_not_call)
        r_approve_all = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_imp_approve",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text="全部批准",
            chat_type="p2p",
        )
        assert llm_calls == 0
        assert r_approve_all["ok"] is True
        assert set(r_approve_all["decided"]) == {req_id_2, req_id_3}
        assert len(r_approve_all["jobs"]) == 2

        improve_cmds = [
            ev
            for ev in published_events
            if ev.kind == EventKind.DASHBOARD_COMMAND
            and ev.payload.get("command") == "improve"
        ]
        assert len(improve_cmds) == 3
        assert len({ev.payload["request_id"] for ev in improve_cmds}) == 3

        # Sequential execution check: if job #1 is RUNNING, SelfImprove.run for #2 defers!
        t0 = h.clock.now()
        running_job = Job(
            key="self_improve:job1",
            playbook="self_improve",
            status=JobStatus.RUNNING,
            created_at=t0,
            events=[],
        )
        await h.store.upsert_job(running_job)
        ev2 = Event(
            kind=EventKind.DASHBOARD_COMMAND,
            payload={
                "command": "improve",
                "request": "改进 B",
                "request_id": "job2",
                "by": "maria",
            },
        )
        job2 = Job(
            key="self_improve:job2",
            playbook="self_improve",
            status=JobStatus.RUNNING,
            created_at=t0 + timedelta(seconds=1),
            events=[ev2.model_dump(mode="json")],
        )
        await h.store.upsert_job(job2)
        ctx = await h.service.context_for(job2, ev2)
        res_wait = await SelfImprove().run(ctx, ev2)
        assert res_wait.retry_after is not None
        assert res_wait.retry_after > 0
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_proactive_feishu_notifications_and_personal_settings_api(
    tmp_path: Path,
) -> None:
    """Every signed-in user configures their Feishu link & notification switches in
    Settings -> Feishu (/api/settings/feishu/me), and FeishuProactiveNotify sends
    DMs for review done, self-improve PR opened/failed, agent questions, merges,
    action failures, and missing scopes — strictly honoring personal opt-outs."""
    h = await Harness.create(tmp_path)
    try:
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.service.info.owner = "maria"
        h.service.settings.base_url = "https://am.example.com"
        h.service.info.base_url = "https://am.example.com"
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "alice", Permission.WRITE)
        h.feishu.app_configured = True
        h.feishu.webhook_configured = True
        h.feishu.chat_members["oc_team_dm"] = [
            {"open_id": "ou_maria", "name": "Maria"},
            {"open_id": "ou_alice", "name": "Alice"},
        ]
        await h.store.set_state(
            "feishu_known_chats",
            [{"chat_id": "oc_team_dm", "last_seen_at": "2026-12-11T00:00:00Z"}],
        )

        pr = make_pr(REPO, 55, title="feat: proactive notifications", author="contrib")
        h.forge.prs[(REPO, 55)] = pr
        await h.store.save_snapshot(pr)
        await h.store.add_assignee(
            PrAssignee(repo=REPO, number=55, login="alice", role="reviewer", by="maria")
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="alice", feishu_open_id="ou_alice")
        )

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # 1. alice (a verified Feishu group member) configures her prefs via /api/settings/feishu/me and sends test DM
        async with _client(app, "alice") as c_alice:
            get0 = await c_alice.get("/api/settings/feishu/me")
            assert get0.status_code == 200
            assert get0.json()["feishu_open_id"] == "ou_alice"
            assert get0.json()["prefs"]["enabled"] is True

            put1 = await c_alice.put(
                "/api/settings/feishu/me",
                json={
                    "feishu_open_id": "ou_alice",
                    "prefs": {
                        "enabled": True,
                        "language": "zh",
                        "reply_mode": "deep",
                        "notify_review_done": True,
                        "notify_self_improve": True,
                        "notify_agent_question": True,
                        "notify_ci_alerts": True,
                        "notify_assign": True,
                        "notify_daily_reminder": True,
                        "notify_system_alerts": True,
                        "quiet_when_ooo": True,
                    },
                },
            )
            assert put1.status_code == 200, put1.text
            assert put1.json()["feishu_open_id"] == "ou_alice"
            assert put1.json()["prefs"]["reply_mode"] == "deep"

            tdm = await c_alice.post("/api/settings/feishu/me/test", json={})
            assert tdm.status_code == 200
            assert tdm.json()["ok"] is True
            assert h.feishu.sent_user_cards[-1][0] == "ou_alice"

        # 2. reply_mode="deep" skips quick_model even when configured
        primary = h.service.settings.routing["chat"].primary
        h.service.service_config = ServiceConfig(
            agents={primary: {"effort": "high", "quick_model": "gemini-4-hydrogen"}}
        )
        seen_budgets: list[str] = []
        h.runner.on(
            TaskKind.CHAT,
            lambda task: (
                seen_budgets.append(task.budget),
                AgentResult(runtime="fake", ok=True, structured={"reply": "ok"}),
            )[1],
        )
        await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_deep",
            chat_id="oc_dm_alice",
            sender_open_id="ou_alice",
            text="看下 PR #55",
            chat_type="p2p",
        )
        assert seen_budgets == ["normal"]

        # 3a. Skipped / handed-off review job (e.g. delegating to followup) MUST NOT
        # send a false "PR review completed" DM.
        h.feishu.sent_user_cards.clear()
        skipped_rev_job = Job(
            key="review:acme/widget:55:handoff",
            playbook="review",
            repo=REPO,
            number=55,
            status=JobStatus.DONE,
            result={
                "skipped": "already reviewed; the follow-up handles new commits",
                "handed_to": "followup",
            },
            events=[{"payload": {"by": "maria"}}],
        )
        await h.store.upsert_job(skipped_rev_job)
        await h.emit(
            Event(
                kind=EventKind.JOB_FINISHED,
                repo=REPO,
                number=55,
                payload={
                    "job": skipped_rev_job.id,
                    "playbook": "review",
                    "status": "done",
                },
            )
        )
        assert h.feishu.sent_user_cards == []

        # 3b. Proactive DM on human-requested PR review finished goes ONLY to requester
        # (not to other PR assignees like alice).
        h.feishu.sent_user_cards.clear()
        rev_job = Job(
            key="review:acme/widget:55",
            playbook="review",
            repo=REPO,
            number=55,
            status=JobStatus.DONE,
            events=[{"payload": {"by": "maria"}}],
        )
        await h.store.upsert_job(rev_job)
        await h.emit(
            Event(
                kind=EventKind.JOB_FINISHED,
                repo=REPO,
                number=55,
                payload={"job": rev_job.id, "playbook": "review", "status": "done"},
            )
        )
        notified_review = {dest for dest, _ in h.feishu.sent_user_cards}
        assert notified_review == {"ou_maria"}
        assert any(
            "PR 评审完成" in c["header"]["title"]["content"]
            for _, c in h.feishu.sent_user_cards
        )
        # PR link MUST use singular /pr/{repo}/{number} (never broken /prs/{repo}/{number})
        for _, c in h.feishu.sent_user_cards:
            md_txt = c["elements"][0]["content"]
            assert "https://am.example.com/pr/acme/widget/55" in md_txt
            assert "/prs/acme/widget/55" not in md_txt

        # 3c. Automatic/unattended review (no human requester) falls back to PR assignees
        h.feishu.sent_user_cards.clear()
        auto_rev_job = Job(
            key="review:acme/widget:55:auto",
            playbook="review",
            repo=REPO,
            number=55,
            status=JobStatus.DONE,
            events=[
                {
                    "kind": "dashboard.command",
                    "payload": {"command": "review", "source": "scan"},
                }
            ],
        )
        await h.store.upsert_job(auto_rev_job)
        await h.emit(
            Event(
                kind=EventKind.JOB_FINISHED,
                repo=REPO,
                number=55,
                payload={
                    "job": auto_rev_job.id,
                    "playbook": "review",
                    "status": "done",
                },
            )
        )
        assert {dest for dest, _ in h.feishu.sent_user_cards} == {"ou_alice"}

        # 3d. PR slash-command review (/am review) notifies only the comment author
        h.feishu.sent_user_cards.clear()
        cmd_rev_job = Job(
            key="review:acme/widget:55:cmd",
            playbook="review",
            repo=REPO,
            number=55,
            status=JobStatus.DONE,
            events=[
                {
                    "kind": "pr.comment",
                    "payload": {
                        "author": "maria",
                        "commands": [{"name": "review", "args": []}],
                    },
                }
            ],
        )
        await h.store.upsert_job(cmd_rev_job)
        await h.emit(
            Event(
                kind=EventKind.JOB_FINISHED,
                repo=REPO,
                number=55,
                payload={"job": cmd_rev_job.id, "playbook": "review", "status": "done"},
            )
        )
        assert {dest for dest, _ in h.feishu.sent_user_cards} == {"ou_maria"}

        # 4. Proactive DM when self-improvement opens a PR (ACTION_EXECUTED code.pr)
        h.feishu.sent_user_cards.clear()
        si_act = make_action(
            ActionKind.CODE_PR,
            REPO,
            CodePrPayload(
                branch="am/self/add-feishu-prefs",
                title="feat(feishu): add personal prefs",
                body="details",
                patch="diff",
            ),
            discriminator="si-1",
            provenance=Provenance(requested_by="alice"),
        )
        si_ref = {
            "pr": 99,
            "url": "https://github.com/acme/widget/pull/99",
            "commit": "abc1234",
        }
        await h.store.add_action(
            ActionRecord(
                action=si_act,
                status=ActionStatus.EXECUTED,
                external_ref=si_ref,
            )
        )
        await h.emit(
            Event(
                kind=EventKind.ACTION_EXECUTED,
                repo=REPO,
                payload={
                    "action_id": si_act.id,
                    "kind": str(ActionKind.CODE_PR),
                    "status": str(ActionStatus.EXECUTED),
                    "ref": si_ref,
                },
            )
        )
        si_dests = {dest for dest, _ in h.feishu.sent_user_cards}
        assert {"ou_alice", "ou_maria"} <= si_dests
        assert any(
            "https://github.com/acme/widget/pull/99" in c["elements"][0]["content"]
            for _, c in h.feishu.sent_user_cards
        )

        # 5. Proactive DM on agent question asked & SCOPE_NEEDED
        h.feishu.sent_user_cards.clear()
        await h.emit(
            Event(
                kind=EventKind.QUESTION_ASKED,
                repo=REPO,
                number=55,
                payload={
                    "asked_for": "alice",
                    "id": "q_1",
                    "kind": "question",
                    "title": "Should we keep backward compatibility?",
                },
            )
        )
        assert any(
            dest == "ou_alice"
            and "智能体等待你的回复" in c["header"]["title"]["content"]
            for dest, c in h.feishu.sent_user_cards
        )

        h.feishu.sent_user_cards.clear()
        await h.emit(
            Event(
                kind=EventKind.SCOPE_NEEDED,
                repo=REPO,
                payload={"scopes": ["workflow"]},
            )
        )
        assert any(
            dest == "ou_maria" and "workflow" in c["elements"][0]["content"]
            for dest, c in h.feishu.sent_user_cards
        )

        # 6. Opt-out honored: alice disables notify_review_done -> no DM sent to her
        # even when she requested the review herself (or on an automatic review).
        async with _client(app, "alice") as c_alice:
            await c_alice.put(
                "/api/settings/feishu/me",
                json={
                    "prefs": {
                        "enabled": True,
                        "notify_review_done": False,
                    }
                },
            )
        h.feishu.sent_user_cards.clear()
        rev_job2 = Job(
            key="review:acme/widget:55:2",
            playbook="review",
            repo=REPO,
            number=55,
            status=JobStatus.DONE,
            events=[{"payload": {"by": "alice"}}],
        )
        await h.store.upsert_job(rev_job2)
        await h.emit(
            Event(
                kind=EventKind.JOB_FINISHED,
                repo=REPO,
                number=55,
                payload={"job": rev_job2.id, "playbook": "review", "status": "done"},
            )
        )
        dests2 = {dest for dest, _ in h.feishu.sent_user_cards}
        assert "ou_alice" not in dests2
        assert "ou_maria" not in dests2
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_group_chat_id_context_and_instant_sync_command(
    tmp_path: Path,
) -> None:
    """Group messages remember chat_id for /api/access, expose chat_id in the agent
    prompt, and let maintainers run `同步群成员身份` directly in-group with 0 LLM calls."""
    from auto_maintainer.web.feishu_bot import list_known_feishu_chats

    h = await Harness.create(tmp_path)
    try:
        h.service.settings.owner = "maria"
        h.service.settings.code_repo = REPO
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.feishu.app_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="bob", feishu_open_id="")
        )
        h.feishu.chat_members["oc_grp_test_1"] = [
            {"open_id": "ou_maria", "name": "Maria"},
            {"open_id": "ou_bob", "name": "bob"},
        ]
        h.feishu.user_info["ou_bob"] = {"name": "bob", "email": "bob@example.com"}

        seen_prompts: list[str] = []
        h.runner.on(
            TaskKind.CHAT,
            lambda task: (
                seen_prompts.append(task.prompt),
                AgentResult(runtime="fake", ok=True, structured={"reply": "hi"}),
            )[1],
        )
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # 1. Normal group chat records chat_id and passes it into agent prompt
        r1 = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_grp_1",
            chat_id="oc_grp_test_1",
            sender_open_id="ou_maria",
            text="这个群的 chat_id 是什么？",
            chat_type="group",
        )
        assert r1["ok"] is True
        assert "chat_id=oc_grp_test_1" in seen_prompts[-1]
        assert "oc_grp_test_1" in await list_known_feishu_chats(h.store)

        # 2. /api/access exposes known feishu_chats & default_feishu_chat_id
        async with _client(app, "maria") as c_maria:
            acc = await c_maria.get("/api/access")
            assert acc.status_code == 200, acc.text
            assert "oc_grp_test_1" in acc.json()["feishu_chats"]
            assert acc.json()["default_feishu_chat_id"] == "oc_grp_test_1"

        # 3. Instant in-group `同步群成员身份` runs with 0 LLM calls and binds @bob
        llm_before = len(seen_prompts)
        r_sync = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_grp_sync",
            chat_id="oc_grp_test_1",
            sender_open_id="ou_maria",
            text="同步群成员身份",
            chat_type="group",
        )
        assert r_sync["ok"] is True
        assert len(seen_prompts) == llm_before  # 0 LLM calls!
        assert r_sync["synced_chat_id"] == "oc_grp_test_1"
        assert [m["login"] for m in r_sync["matched"]] == ["bob"]
        profs = {p.login: p for p in await h.store.list_member_dispatch(REPO)}
        assert profs["bob"].feishu_open_id == "ou_bob"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_group_strict_bot_mention_and_private_bind_dm(
    tmp_path: Path,
) -> None:
    """In group chats:
    1. Bot stays silent unless THIS bot's own open_id is @mentioned (ignores
       @other_human, @all, plain messages, and 'am ...').
    2. Unbound user's one-time bind link is NEVER posted into the group chat;
       it is sent privately via 1-on-1 DM to prevent bind hijacking."""
    import json

    h = await Harness.create(tmp_path)
    try:
        h.service.settings.base_url = "https://am.example.com"
        h.feishu.app_configured = True
        h.feishu.bot_open_id = "ou_am_bot_123"
        h.feishu.bot_name = "auto-maintainer"
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        async def _post_group(
            evt_id: str, text: str, mentions: list[dict[str, Any]]
        ) -> dict[str, Any]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                r = await client.post(
                    "/webhooks/feishu",
                    json={
                        "header": {
                            "event_id": evt_id,
                            "event_type": "im.message.receive_v1",
                        },
                        "event": {
                            "sender": {
                                "sender_type": "user",
                                "sender_id": {"open_id": "ou_newbie"},
                            },
                            "message": {
                                "message_id": f"om_{evt_id}",
                                "chat_id": "oc_team_grp",
                                "chat_type": "group",
                                "message_type": "text",
                                "content": json.dumps({"text": text}),
                                "mentions": mentions,
                            },
                        },
                    },
                )
                assert r.status_code == 200
                return r.json()

        # 1a. Plain group message -> ignored
        r_plain = await _post_group("e1", "大家好", [])
        assert r_plain.get("ignored") == "group message without bot mention"

        # 1b. Group message starting with "am " -> ignored
        r_am = await _post_group("e2", "am I free tomorrow?", [])
        assert r_am.get("ignored") == "group message without bot mention"

        # 1c. Group message @mentioning another human -> ignored!
        r_other = await _post_group(
            "e3",
            "@_user_1 帮我看下这个PR",
            [
                {
                    "key": "@_user_1",
                    "id": {"open_id": "ou_teammate_999"},
                    "name": "Alice",
                }
            ],
        )
        assert r_other.get("ignored") == "group message without bot mention"

        # 1d. Group message @all -> ignored!
        r_all = await _post_group(
            "e4",
            "@_all 今晚发版",
            [{"key": "@_all", "id": {"open_id": "all"}, "name": "所有人"}],
        )
        assert r_all.get("ignored") == "group message without bot mention"

        # 1e. Group message explicitly @mentioning THIS bot -> accepted!
        r_bot = await _post_group(
            "e5",
            "@_user_1 你好",
            [
                {
                    "key": "@_user_1",
                    "id": {"open_id": "ou_am_bot_123"},
                    "name": "auto-maintainer",
                }
            ],
        )
        assert r_bot.get("ignored") is None

        # 2. Unbound user in group chat -> bind URL goes ONLY via private DM, NEVER in group!
        import asyncio

        await asyncio.sleep(0.05)
        h.feishu.replied_messages.clear()
        h.feishu.sent_user_cards.clear()
        res = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_bind_grp",
            chat_id="oc_team_grp",
            sender_open_id="ou_newbie",
            text="你好",
            chat_type="group",
        )
        assert res["bound"] is False
        tok = res["bind_token"]
        # Private DM to ou_newbie carries the bind link
        assert any(
            dest == "ou_newbie"
            and f"/feishu/bind/{tok}" in json.dumps(card, ensure_ascii=False)
            for dest, card in h.feishu.sent_user_cards
        )
        # Group replies NEVER contain any bind token or /feishu/bind/ URL!
        assert len(h.feishu.replied_messages) >= 1
        for _, grp_card in h.feishu.replied_messages:
            grp_json = json.dumps(grp_card, ensure_ascii=False)
            assert tok not in grp_json
            assert "/feishu/bind/" not in grp_json
        assert "私聊" in json.dumps(
            h.feishu.replied_messages[-1][1], ensure_ascii=False
        )
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_chat_bind_identity_and_alias_service_maintainer_only(
    tmp_path: Path,
) -> None:
    """Only a service maintainer (owner or service admin) can bind others' Feishu
    identities & aliases in chat; supports both @mention open_id and Chinese name
    lookup from the current Feishu group, and auto-saves PersonAlias entries."""
    h = await Harness.create(tmp_path)
    try:
        code_repo = "acme/auto-maintainer"
        h.service.settings.owner = "maria"
        h.service.settings.code_repo = code_repo
        h.forge.set_permission(code_repo, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        # alice is an ADMIN on target REPO, but NOT a service maintainer!
        h.forge.set_permission(REPO, "alice", Permission.ADMIN)
        h.forge.set_permission(code_repo, "alice", Permission.READ)
        h.feishu.app_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="alice", feishu_open_id="ou_alice")
        )
        h.feishu.chat_members["oc_grp_bind"] = [
            {"open_id": "ou_panhe", "name": "潘鹤"},
            {"open_id": "ou_yangke", "name": "杨轲"},
        ]

        seen_prompts: list[str] = []
        h.runner.on(
            TaskKind.CHAT,
            lambda task: (
                seen_prompts.append(task.prompt),
                AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={
                        "reply": "好的，正在建立飞书与 GitHub 身份及别名绑定。",
                        "proposals": [
                            {
                                "kind": "bind_feishu",
                                "logins": ["panhe"],
                                "feishu_name": "潘鹤",
                                "feishu_open_id": "ou_panhe",
                            },
                            {
                                "kind": "bind_feishu",
                                "logins": ["YangKe1427"],
                                "feishu_name": "杨轲",
                            },
                        ],
                    },
                ),
            )[1],
        )
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # 1. Repo admin alice (NOT service maintainer) is DENIED!
        r_denied = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_bind_deny",
            chat_id="oc_grp_bind",
            sender_open_id="ou_alice",
            text="@_user_1 @_user_2 是 panhe，杨轲 是 YangKe1427",
            chat_type="group",
            mentions=[
                {
                    "key": "@_user_1",
                    "name": "auto-maintainer",
                    "id": {"open_id": "ou_bot_self"},
                },
                {
                    "key": "@_user_2",
                    "name": "潘鹤",
                    "id": {"open_id": "ou_panhe"},
                },
            ],
            bot_open_id="ou_bot_self",
        )
        assert r_denied["ok"] is True
        assert any("Permission denied" in n for n in r_denied.get("notes", []))
        assert await h.store.list_aliases() == []
        profs_after_deny = {
            p.login: p for p in await h.store.list_member_dispatch(REPO)
        }
        assert "panhe" not in profs_after_deny
        assert "YangKe1427" not in profs_after_deny

        # 2. Service owner maria succeeds: saves BOTH open_ids AND PersonAliases!
        r_ok = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_bind_ok",
            chat_id="oc_grp_bind",
            sender_open_id="ou_maria",
            text="@_user_1 @_user_2 是 panhe，杨轲 是 YangKe1427",
            chat_type="group",
            mentions=[
                {
                    "key": "@_user_1",
                    "name": "auto-maintainer",
                    "id": {"open_id": "ou_bot_self"},
                },
                {
                    "key": "@_user_2",
                    "name": "潘鹤",
                    "id": {"open_id": "ou_panhe"},
                },
            ],
            bot_open_id="ou_bot_self",
        )
        assert r_ok["ok"] is True
        # Prompt received expanded @潘鹤 text AND mentioned open_id context
        assert "@潘鹤 是 panhe" in seen_prompts[-1]
        assert "潘鹤 (open_id=ou_panhe)" in seen_prompts[-1]

        profs = {p.login: p for p in await h.store.list_member_dispatch(REPO)}
        assert profs["panhe"].feishu_open_id == "ou_panhe"
        assert profs["YangKe1427"].feishu_open_id == "ou_yangke"

        aliases = {a.login: a.alias for a in await h.store.list_aliases()}
        assert aliases["panhe"] == "潘鹤"
        assert aliases["YangKe1427"] == "杨轲"
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_shared_group_chat_system_with_strict_permission_isolation(
    tmp_path: Path,
) -> None:
    """Real group chat system:
    1. Unmentioned Feishu group messages are silently recorded (0 LLM calls, secrets redacted).
    2. All group members share ONE group room thread (`feishu_grp_<chat_id>`), visible on Web.
    3. Different speakers NEVER share/resume each other's CLI session and NEVER inherit
       permissions from the room creator or previous speaker.
    4. Group ChatRequests track `requested_by`, so another non-owner cannot approve them.
    5. Web replies in a Feishu-linked group room mirror back to the Feishu group."""
    import asyncio
    import json

    h = await Harness.create(tmp_path)
    try:
        code_repo = "acme/auto-maintainer"
        h.service.settings.owner = "maria"
        h.service.settings.code_repo = code_repo
        h.service.settings.base_url = "https://am.example.com"
        h.forge.set_permission(code_repo, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "alice", Permission.WRITE)
        h.forge.set_permission(REPO, "bob", Permission.WRITE)
        h.feishu.app_configured = True
        h.feishu.bot_open_id = "ou_am_bot"
        h.feishu.chat_members["oc_shared_team"] = [
            {"open_id": "ou_maria", "name": "Maria"},
            {"open_id": "ou_alice", "name": "Alice"},
            {"open_id": "ou_bob", "name": "Bob"},
        ]
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="alice", feishu_open_id="ou_alice")
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="bob", feishu_open_id="ou_bob")
        )
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # 1. Silent passive group message from alice (no @bot) -> 0 LLM calls, 0 replies,
        # stored passively with secrets redacted.
        seen_tasks: list[Any] = []
        h.runner.on(
            TaskKind.CHAT,
            lambda task: (
                seen_tasks.append(task),
                AgentResult(
                    runtime="fake",
                    ok=True,
                    session_id=f"sess_{task.requested_by}",
                    structured={"reply": f"回复 @{task.requested_by}"},
                ),
            )[1],
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            wh = await client.post(
                "/webhooks/feishu",
                json={
                    "header": {
                        "event_id": "evt_passive_1",
                        "event_type": "im.message.receive_v1",
                    },
                    "event": {
                        "sender": {
                            "sender_type": "user",
                            "sender_id": {"open_id": "ou_alice"},
                        },
                        "message": {
                            "message_id": "om_passive_1",
                            "chat_id": "oc_shared_team",
                            "chat_type": "group",
                            "message_type": "text",
                            "content": json.dumps(
                                {
                                    "text": "大家讨论下 v0.2 发布计划，别泄露 ghp_abcdefghijklmnopqrstuvwxyz1234567890"
                                }
                            ),
                            "mentions": [],
                        },
                    },
                },
            )
            assert wh.status_code == 200
            assert wh.json().get("ignored") == "group message without bot mention"
        tid = "feishu_grp_oc_shared_team"
        msgs0: list[Any] = []
        for _ in range(40):
            msgs0 = await h.store.list_messages(tid)
            if msgs0:
                break
            await asyncio.sleep(0.05)
        assert seen_tasks == []
        assert h.feishu.replied_messages == []
        assert len(msgs0) == 1
        assert msgs0[0].passive is True
        assert msgs0[0].author == "alice"
        assert "v0.2 发布计划" in msgs0[0].text
        assert "ghp_abcdefghijklmnopqrstuvwxyz1234567890" not in msgs0[0].text

        # 2. maria (service owner) @s bot in the SAME group -> sees alice's passive context!
        r_maria = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_grp_maria",
            chat_id="oc_shared_team",
            sender_open_id="ou_maria",
            text="结合刚才讨论帮我总结下",
            chat_type="group",
        )
        assert r_maria["ok"] is True
        assert r_maria["thread_id"] == tid
        assert len(seen_tasks) == 1
        assert seen_tasks[-1].requested_by == "maria"
        assert "[group chat - @alice]:" in seen_tasks[-1].prompt
        assert "v0.2 发布计划" in seen_tasks[-1].prompt

        # 3. bob (non-service-maintainer) speaks next in the SAME shared group room!
        # Must share context, NEVER resume maria's CLI session, and be denied bind_feishu!
        h.runner.on(
            TaskKind.CHAT,
            lambda task: (
                seen_tasks.append(task),
                AgentResult(
                    runtime="fake",
                    ok=True,
                    session_id="sess_bob",
                    structured={
                        "reply": "好的，尝试处理。",
                        "proposals": [
                            {
                                "kind": "bind_feishu",
                                "logins": ["victim"],
                                "feishu_name": "某人",
                                "feishu_open_id": "ou_victim",
                            },
                            {
                                "kind": "improve",
                                "request": "Bob 的改进提议",
                            },
                        ],
                    },
                ),
            )[1],
        )
        r_bob = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_grp_bob",
            chat_id="oc_shared_team",
            sender_open_id="ou_bob",
            text="帮我绑定一下某人，再提个改进",
            chat_type="group",
        )
        assert r_bob["ok"] is True
        assert r_bob["thread_id"] == tid
        bob_task = seen_tasks[-1]
        assert bob_task.requested_by == "bob"
        assert bob_task.resume_session is None  # NEVER resumes maria's CLI session!
        assert "user (@maria):" in bob_task.prompt  # Shared group context preserved!
        assert any("Permission denied" in n for n in r_bob.get("notes", []))
        assert len(r_bob["requests"]) == 1
        bob_req_id = r_bob["requests"][0]["id"]
        assert r_bob["requests"][0]["requested_by"] == "bob"

        # 4. Third user alice (non-owner) CANNOT approve bob's improve request card!
        async with _client(app, "alice") as c_alice:
            deny_approve = await c_alice.post(
                f"/api/chat/threads/{tid}/requests/{bob_req_id}/approve"
            )
            assert deny_approve.status_code in (403, 404)

            # Both alice and maria can see the shared group room on Web /api/chat/threads!
            tlist = await c_alice.get("/api/chat/threads")
            assert tlist.status_code == 200
            assert any(th["id"] == tid and th["kind"] == "group" for th in tlist.json())
            mlist = await c_alice.get(f"/api/chat/threads/{tid}/messages")
            assert mlist.status_code == 200
            assert len(mlist.json()) >= 5

        # 5. Web message in Feishu-linked group room mirrors the reply back to Feishu group!
        h.feishu.sent_cards.clear()
        h.runner.on(
            TaskKind.CHAT,
            lambda task: (
                seen_tasks.append(task),
                AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={"reply": "网页端群聊已同步回飞书群！"},
                ),
            )[1],
        )
        async with _client(app, "maria") as c_maria:
            post_web = await c_maria.post(
                f"/api/chat/threads/{tid}/messages",
                json={"text": "从网页群聊同步一条进展"},
            )
            assert post_web.status_code == 200, post_web.text
        # Wait briefly for background _run_turn to finish and mirror to Feishu
        for _ in range(40):
            if h.feishu.sent_cards:
                break
            await asyncio.sleep(0.05)
        assert len(h.feishu.sent_cards) == 1
        mirrored_cid, mirrored_card = h.feishu.sent_cards[0]
        assert mirrored_cid == "oc_shared_team"
        assert "网页端群聊已同步回飞书群" in json.dumps(
            mirrored_card, ensure_ascii=False
        )
        assert "<at id=ou_maria></at>" in json.dumps(mirrored_card, ensure_ascii=False)
    finally:
        await h.close()


def test_enrich_feishu_markdown_links_and_mentions() -> None:
    """Feishu markdown enricher rewrites PR/Issue refs & GitHub URLs to Auto-Maintainer
    links (never /prs/...) and converts @login / @alias into native <at id=ou_...>."""
    from auto_maintainer.domain.feishu_prefs import enrich_feishu_markdown

    raw = (
        "请 **@panhe1818** 和 @颜宇辰 优先看 PR #2051、Issue #1943、"
        "以及 RLinf/RLinf#2060 和 https://github.com/RLinf/RLinf/pull/2055。\n"
        "也顺手修复错链 [看草稿](https://am.example.com/prs/RLinf/RLinf/2051) "
        "并保留 [GitHub 原文](https://github.com/RLinf/RLinf/pull/2051)、"
        "代码 `#2051 @panhe1818` 与邮箱 test@panhe1818.com。"
    )
    out = enrich_feishu_markdown(
        raw,
        base_url="https://am.example.com",
        default_repo="RLinf/RLinf",
        managed_repos=["RLinf/RLinf", "RLinf/RPent"],
        issue_numbers={("RLinf/RLinf", 1943)},
        mention_map={"panhe1818": "ou_panhe", "颜宇辰": "ou_yuchen"},
    )
    assert "<at id=ou_panhe></at>" in out
    assert "<at id=ou_yuchen></at>" in out
    assert "**<at" not in out
    assert "[PR #2051](https://am.example.com/pr/RLinf/RLinf/2051)" in out
    assert "[Issue #1943](https://am.example.com/issues/RLinf/RLinf/1943)" in out
    assert "[RLinf/RLinf#2060](https://am.example.com/pr/RLinf/RLinf/2060)" in out
    assert "[PR #2055](https://am.example.com/pr/RLinf/RLinf/2055)" in out
    assert "[看草稿](https://am.example.com/pr/RLinf/RLinf/2051)" in out
    assert "/prs/RLinf/RLinf/2051" not in out
    # Explicit GitHub link, inline code, and email remain intact
    assert "[GitHub 原文](https://github.com/RLinf/RLinf/pull/2051)" in out
    assert "`#2051 @panhe1818`" in out
    assert "test@panhe1818.com" in out


@pytest.mark.asyncio
async def test_feishu_bot_reply_enriches_am_links_and_mentions(tmp_path: Path) -> None:
    """Bot replies in Feishu automatically link PR/Issue numbers to Auto-Maintainer
    and convert @teammate / @中文名 into native Feishu <at id=ou_...> mentions."""
    h = await Harness.create(tmp_path)
    try:
        h.service.settings.owner = "maria"
        h.service.info.owner = "maria"
        h.service.settings.base_url = "https://am.example.com"
        h.service.info.base_url = "https://am.example.com"
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "alice", Permission.WRITE)
        h.feishu.app_configured = True
        h.feishu.bot_open_id = "ou_bot"

        pr = make_pr(REPO, 88, title="feat: enrich links", author="alice")
        h.forge.prs[(REPO, 88)] = pr
        await h.store.save_snapshot(pr)
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="alice", feishu_open_id="ou_alice")
        )
        from auto_maintainer.domain.records import PersonAlias

        await h.store.set_alias(
            PersonAlias(login="alice", alias="爱丽丝", set_by="maria")
        )

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "已通知 @alice 和 @爱丽丝 查看 PR #88 与 https://github.com/acme/widget/pull/88。"
                },
            ),
        )
        res = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_enrich_1",
            chat_id="oc_group_enrich",
            sender_open_id="ou_maria",
            text="看下 PR #88",
            chat_type="group",
        )
        assert res["ok"] is True
        reply_md = res["reply"]
        assert "<at id=ou_alice></at>" in reply_md
        assert "https://am.example.com/pr/acme/widget/88" in reply_md
        assert "https://github.com/acme/widget/pull/88" not in reply_md
        assert "/prs/acme/widget/88" not in reply_md
    finally:
        await h.close()


def test_digest_prioritizes_scrum_tracked_prs_over_stale() -> None:
    """Digest core actions prioritize Scrum-tracked PRs and active mainline PRs,
    while demoting long-stale PRs into a concise reminder instead of core items."""
    from datetime import UTC, datetime, timedelta

    from auto_maintainer.domain.dispatch import (
        PrCourtStatus,
        build_digest_action_items,
    )
    from auto_maintainer.domain.mainlines import (
        FeishuFetchedDoc,
        PrMainlineMatch,
        extract_doc_tracked_pr_numbers,
    )

    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    pr_stale = make_pr(
        REPO, 101, title="old abandoned PR", author="contrib"
    ).model_copy(update={"updated_at": now - timedelta(days=30)})
    pr_mainline = make_pr(
        REPO, 102, title="active mainline PR", author="alice"
    ).model_copy(update={"updated_at": now - timedelta(days=2)})
    pr_scrum = make_pr(REPO, 103, title="Scrum P0 sprint PR", author="bob").model_copy(
        update={"updated_at": now - timedelta(days=1)}
    )

    scrum_doc = FeishuFetchedDoc(
        source_id="scrum",
        title="RLinf Scrum",
        kind="wiki",
        revision="1",
        markdown="本周重点追踪 https://github.com/acme/widget/pull/103 尽快评审合入",
    )
    tracked = extract_doc_tracked_pr_numbers(
        [scrum_doc], repo=REPO, open_pr_numbers=[101, 102, 103]
    )
    assert tracked == {103}

    courts = {
        101: PrCourtStatus(
            number=101,
            court="reviewer",
            holders=["maria"],
            waiting_hours=720.0,
            overdue=True,
        ),
        102: PrCourtStatus(
            number=102,
            court="reviewer",
            holders=["alice"],
            waiting_hours=48.0,
            overdue=False,
        ),
        103: PrCourtStatus(
            number=103,
            court="reviewer",
            holders=["maria"],
            waiting_hours=24.0,
            overdue=False,
        ),
    }
    alignments = {
        102: PrMainlineMatch(
            repo=REPO, number=102, mainline_id="ml_1", alignment="on_track"
        ),
    }
    actions, suggestions = build_digest_action_items(
        open_prs=[pr_stale, pr_mainline, pr_scrum],
        courts=courts,
        pr_suggestions={},
        feishu_ids={"maria": "ou_maria", "alice": "ou_alice"},
        language="zh",
        base_url="https://am.example.com",
        repo=REPO,
        tracked_prs=tracked,
        pr_alignments=alignments,
        now=now,
    )
    assert len(actions) == 2
    assert "📋[Scrum]" in actions[0] and "#103" in actions[0]
    assert "[主线]" in actions[1] and "#102" in actions[1]
    # Stale PR #101 is NOT in core actions, but IS summarized in stale reminder
    assert all("#101" not in a for a in actions)
    assert any("长期未更新提醒" in s and "#101" in s for s in suggestions)


@pytest.mark.asyncio
async def test_feishu_bot_reads_feishu_docs_via_prefetch_and_records_door(
    tmp_path: Path,
) -> None:
    """Feishu bot pre-fetches Feishu doc links pasted in chat and also exposes
    read-only /api/feishu/doc and /api/feishu/docs through the am-read records door."""
    import json
    from urllib.parse import quote

    from auto_maintainer.domain.mainlines import FeishuFetchedDoc

    h = await Harness.create(tmp_path)
    try:
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.service.info.owner = "maria"
        h.service.settings.base_url = "https://am.example.com"
        h.service.info.base_url = "https://am.example.com"
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        h.feishu.bot_open_id = "ou_bot"
        doc_url = "https://infinigence.feishu.cn/docx/DocLive999"
        h.feishu.docs["DocLive999"] = FeishuFetchedDoc(
            source_id="live",
            title="RLinf v0.5 Scrum",
            kind="docx",
            revision="42",
            markdown="# 本周进展\n- PR #2051 待评审\n- 真机控制器联调完成",
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        seen_prompts: list[str] = []
        h.runner.on(
            TaskKind.CHAT,
            lambda task: (
                seen_prompts.append(task.prompt),
                AgentResult(
                    runtime="fake",
                    ok=True,
                    structured={"reply": "已读取飞书文档 RLinf v0.5 Scrum！"},
                ),
            )[1],
        )

        # 1. Pasting a Feishu doc link in Feishu chat auto-fetches it into the agent prompt
        res = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_doc_1",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text=f"帮我总结一下这个飞书文档 {doc_url}",
            chat_type="p2p",
        )
        assert res["ok"] is True
        assert seen_prompts
        assert "RLinf v0.5 Scrum" in seen_prompts[0]
        assert "真机控制器联调完成" in seen_prompts[0]
        assert "/api/feishu/doc" in seen_prompts[0]

        # 2. am-read records door can also fetch any Feishu doc URL on demand
        door = app.state.records
        tok = await door.grant("maria")
        try:
            code, body = await door.read(
                tok, f"/api/feishu/doc?url={quote(doc_url, safe='')}"
            )
            assert code == 200, body
            payload = json.loads(body)
            assert payload["ok"] is True
            assert payload["title"] == "RLinf v0.5 Scrum"
            assert "真机控制器联调完成" in payload["markdown"]

            code_docs, body_docs = await door.read(tok, f"/api/feishu/docs?repo={REPO}")
            assert code_docs == 200, body_docs
            assert json.loads(body_docs)["repo"] == REPO
        finally:
            door.revoke(tok)
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_chat_proposal_coerces_string_numbers_starts_fix_ci_and_unstick_group(
    tmp_path: Path,
) -> None:
    """ProposedAction coerces string numbers (MiniMax quirk), starts kind=fix_ci
    from Feishu chat, and group/Feishu rooms recover from stale fallback runtimes."""
    from auto_maintainer.domain.profile import Route
    from auto_maintainer.domain.snapshot import CheckRun
    from auto_maintainer.web.chat import ChatAnswer, turn_route

    # 1. Schema allows string or integer and coerces string numbers cleanly
    ans = ChatAnswer.model_validate(
        {
            "reply": "ok",
            "proposals": [
                {
                    "kind": "fix_ci",
                    "repo": REPO,
                    "number": "1916",
                    "run_id": "999",
                    "numbers": ["1916", "#2051"],
                    "jobs": ["unit-tests"],
                }
            ],
        }
    )
    assert ans.proposals[0].number == 1916
    assert ans.proposals[0].run_id == 999
    assert ans.proposals[0].numbers == [1916, 2051]

    # 2. End-to-end Feishu chat -> kind=fix_ci with string "1916" starts fix_ci job
    h = await Harness.create(tmp_path)
    try:
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.service.info.owner = "maria"
        h.service.settings.base_url = "https://am.example.com"
        h.service.info.base_url = "https://am.example.com"
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        h.feishu.bot_open_id = "ou_bot"

        pr = make_pr(
            REPO,
            1916,
            title="feat(cli): add unified CLI",
            author="maria",
            checks=[
                CheckRun(
                    id=501,
                    name="unit-tests",
                    status="completed",
                    conclusion="failure",
                    summary="test failed",
                )
            ],
        )
        h.forge.prs[(REPO, 1916)] = pr
        await h.store.save_snapshot(pr)
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "好的，正在为 #1916 启动 Fix CI。",
                    "proposals": [
                        {
                            "kind": "fix_ci",
                            "repo": REPO,
                            "number": "1916",
                            "jobs": ["unit-tests"],
                        }
                    ],
                },
            ),
        )
        res = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_fix_ci_1",
            chat_id="oc_group_fixci",
            sender_open_id="ou_maria",
            text="修复1916的ci",
            chat_type="group",
        )
        assert res["ok"] is True
        assert len(res["jobs"]) == 1
        assert any("Started Fix CI" in n for n in res["notes"])

        # 3. Perpetual group room drops stale fallback runtime when speaker changes
        #    or preferred agent is healthy again
        from auto_maintainer.domain.records import ChatThread

        grp_thread = ChatThread(
            id="feishu_grp_oc_test",
            owner="maria",
            kind="group",
            feishu_chat_id="oc_test",
            runtime="claude-code",
            session="sess_stale_minimax",
            last_speaker="maria",
        )
        base_route = Route(primary="antigravity", fallback=["claude-code"])
        # Different speaker never inherits previous speaker's fallback runtime
        r_bob, res_bob = await turn_route(h.service, "bob", grp_thread, base_route)
        assert r_bob.primary == "antigravity"
        assert res_bob is None
        # Same speaker in a perpetual Feishu/group room also recovers to preferred
        # ready agent instead of staying stuck on a temporary fallback runtime
        r_maria, res_maria = await turn_route(
            h.service, "maria", grp_thread, base_route
        )
        assert r_maria.primary == "antigravity"
        assert res_maria is None
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_chat_and_feishu_code_merge_and_service_deploy_strictly_gated(
    tmp_path: Path,
) -> None:
    """Chat and Feishu can trigger code.merge and service.deploy strictly for
    ``code_maintainer`` (the service owner); non-owners are refused, merge blockers
    stop both merge and paired deploy, and merge+deploy in one turn runs in order."""
    from auto_maintainer.domain.snapshot import (
        CheckConclusion,
        CheckRun,
        CheckStatus,
    )
    from auto_maintainer.testing.fakes import FakeUpdater
    from auto_maintainer.web.auth import User
    from auto_maintainer.web.chat import ChatAnswer, apply_chat_proposals

    code_repo = "acme/auto-maintainer"
    h = await Harness.create(tmp_path)
    try:
        updater = FakeUpdater(running="a" * 40)
        updater.upstream = "b" * 40
        h.service.a.updater = updater
        h.service.actuator.x.updater = updater
        h.service.settings.code_repo = code_repo
        h.service.info.code_repo = code_repo
        h.service.actuator.x.code_repo = code_repo
        h.service.settings.owner = "maria"
        h.service.info.owner = "maria"
        h.service.settings.base_url = "https://am.example.com"
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(REPO, "walt", Permission.ADMIN)
        h.forge.set_permission(code_repo, "maria", Permission.ADMIN)
        h.forge.set_permission(code_repo, "walt", Permission.ADMIN)
        h.feishu.app_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="walt", feishu_open_id="ou_walt")
        )

        failing_pr = make_pr(
            code_repo,
            11,
            title="feat(chat): failing ci",
            head_ref="am/self/fail-11",
            checks=[
                CheckRun(
                    id=1,
                    name="CI",
                    workflow="CI",
                    run_id=10,
                    status=CheckStatus.COMPLETED,
                    conclusion=CheckConclusion.FAILURE,
                )
            ],
        )
        ready_pr = make_pr(
            code_repo,
            12,
            title="feat(chat): ready to merge",
            head_ref="am/self/ready-12",
            checks=[
                CheckRun(
                    id=2,
                    name="CI",
                    workflow="CI",
                    run_id=11,
                    status=CheckStatus.COMPLETED,
                    conclusion=CheckConclusion.SUCCESS,
                )
            ],
        )
        h.forge.put_pr(failing_pr)
        h.forge.put_pr(ready_pr)

        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # 1. Non-owner (even repo admin + code_repo admin walt) is strictly refused
        #    for both code_merge and service_deploy in Feishu group chat.
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "尝试合并并部署。",
                    "proposals": [
                        {"kind": "code_merge", "number": 12},
                        {"kind": "service_deploy"},
                    ],
                },
            ),
        )
        r_denied = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_walt_1",
            chat_id="oc_ops_grp",
            sender_open_id="ou_walt",
            text="合并 PR #12 然后部署",
            chat_type="group",
        )
        assert r_denied["ok"] is True
        assert sum(1 for n in r_denied["notes"] if "Permission denied" in n) == 2
        assert h.forge.writes_of("merge_service_pr") == []
        assert updater.deployed == []

        # 2. Owner trying to merge a PR with failing CI + deploy in one turn:
        #    merge is blocked and paired deploy is skipped.
        ans_fail = ChatAnswer.model_validate(
            {
                "reply": "尝试合并 #11 并部署。",
                "proposals": [
                    {"kind": "code_merge", "number": 11},
                    {"kind": "service_deploy"},
                ],
            }
        )
        res_fail = await apply_chat_proposals(
            h.service, User(login="maria"), "thr_1", ans_fail, [REPO]
        )
        assert any("Cannot merge" in n for n in res_fail["notes"])
        assert any("Skipped deploy" in n for n in res_fail["notes"])
        assert h.forge.writes_of("merge_service_pr") == []
        assert updater.deployed == []

        # 3. Owner asks in Feishu to merge #12 and then deploy (even if proposals are
        #    emitted out of order): code_merge runs first, then service_deploy deploys
        #    the resulting merge commit SHA.
        h.runner.on(
            TaskKind.CHAT,
            lambda task: AgentResult(
                runtime="fake",
                ok=True,
                structured={
                    "reply": "好的，马上合并 #12 并部署。",
                    "proposals": [
                        {"kind": "service_deploy"},
                        {"kind": "code_merge", "number": 12},
                    ],
                },
            ),
        )
        r_ok = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_maria_1",
            chat_id="oc_ops_grp",
            sender_open_id="ou_maria",
            text="合并 #12 然后部署",
            chat_type="group",
        )
        await h.settle()
        assert r_ok["ok"] is True
        assert any(f"Merged {code_repo}#12" in n for n in r_ok["notes"])
        assert any(
            f"Queued deploy of {code_repo}@ssssssssssss" in n for n in r_ok["notes"]
        )
        assert h.forge.writes_of("merge_service_pr")[0]["number"] == 12
        assert updater.deployed == ["s" * 40]
        assert h.service.restart_requested.is_set()

        # 4. Standalone service_deploy without SHA fetches upstream tip; when already
        #    up to date it reports no deploy needed; invalid SHA is refused.
        updater.deployed.clear()
        updater.running = "a" * 40
        updater.upstream = "c" * 40
        res_dep = await apply_chat_proposals(
            h.service,
            User(login="maria"),
            "thr_2",
            ChatAnswer.model_validate(
                {"reply": "部署最新提交。", "proposals": [{"kind": "service_deploy"}]}
            ),
            [REPO],
        )
        await h.settle()
        assert updater.status_refreshes >= 1
        assert updater.deployed == ["c" * 40]
        assert any("cccccccccccc" in n for n in res_dep["notes"])

        updater.deployed.clear()
        updater.running = "c" * 40
        updater.upstream = "c" * 40
        res_noop = await apply_chat_proposals(
            h.service,
            User(login="maria"),
            "thr_2",
            ChatAnswer.model_validate(
                {"reply": "检查部署。", "proposals": [{"kind": "service_deploy"}]}
            ),
            [REPO],
        )
        assert updater.deployed == []
        assert any("already running" in n for n in res_noop["notes"])

        res_bad_sha = await apply_chat_proposals(
            h.service,
            User(login="maria"),
            "thr_2",
            ChatAnswer.model_validate(
                {
                    "reply": "部署。",
                    "proposals": [{"kind": "service_deploy", "sha": "--bad-ref"}],
                }
            ),
            [REPO],
        )
        assert updater.deployed == []
        assert any("Invalid commit SHA" in n for n in res_bad_sha["notes"])
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_group_improve_lifecycle_feedback_open_merge_deploy(
    tmp_path: Path,
) -> None:
    """An improve request initiated from a Feishu group chat receives automatic
    status feedback in that same group when the PR is opened, merged, and deployed
    (and on failure or post-restart deploy confirmation), without duplicates."""
    from auto_maintainer.domain.actions import CodeMergePayload, ServiceDeployPayload
    from auto_maintainer.domain.feishu_prefs import FEISHU_SELF_IMPROVE_GROUPS_KEY
    from auto_maintainer.domain.records import ChatThread
    from auto_maintainer.testing.fakes import FakeUpdater

    code_repo = "acme/auto-maintainer"
    grp_cid = "oc_feishu_improve_grp"
    h = await Harness.create(tmp_path)
    try:
        h.service.settings.code_repo = code_repo
        h.service.info.code_repo = code_repo
        h.service.settings.owner = "maria"
        h.service.info.owner = "maria"
        h.service.settings.base_url = "https://am.example.com"
        h.service.info.base_url = "https://am.example.com"
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.forge.set_permission(code_repo, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )

        # Originating Feishu group thread and a non-group DM thread
        grp_thread = ChatThread(
            id="feishu_grp_oc_feishu_improve_grp",
            owner="maria",
            kind="group",
            feishu_chat_id=grp_cid,
            repo=REPO,
            title="飞书群聊 · acme/widget",
        )
        dm_thread = ChatThread(
            id="feishu_p2p_oc_dm_maria",
            owner="maria",
            kind="direct",
            repo=REPO,
            title="飞书私聊 · acme/widget",
        )
        await h.store.save_thread(grp_thread)
        await h.store.save_thread(dm_thread)

        # 1. PR Opened (code.pr executed) -> sends status card to the originating group
        h.feishu.sent_cards.clear()
        pr_act = make_action(
            ActionKind.CODE_PR,
            code_repo,
            CodePrPayload(
                branch="am/self/group-feedback-21",
                title="feat(feishu): group lifecycle feedback",
                body="details",
                patch="diff",
                requested_by="maria",
                approved_by="maria",
                thread_id=grp_thread.id,
            ),
            discriminator="si-grp-21",
            provenance=Provenance(requested_by="maria"),
        )
        pr_ref = {
            "pr": 21,
            "url": f"https://github.com/{code_repo}/pull/21",
            "commit": "1" * 40,
        }
        await h.store.add_action(
            ActionRecord(
                action=pr_act, status=ActionStatus.EXECUTED, external_ref=pr_ref
            )
        )
        await h.emit(
            Event(
                kind=EventKind.ACTION_EXECUTED,
                repo=code_repo,
                payload={
                    "action_id": pr_act.id,
                    "kind": str(ActionKind.CODE_PR),
                    "status": str(ActionStatus.EXECUTED),
                    "ref": pr_ref,
                },
            )
        )
        grp_open_cards = [c for cid, c in h.feishu.sent_cards if cid == grp_cid]
        assert len(grp_open_cards) == 1
        assert "已开启 PR" in grp_open_cards[0]["header"]["title"]["content"]
        assert pr_ref["url"] in grp_open_cards[0]["elements"][0]["content"]

        # 2. PR Merged (code.merge executed) -> sends merged card to the same group
        h.feishu.sent_cards.clear()
        merge_act = make_action(
            ActionKind.CODE_MERGE,
            code_repo,
            CodeMergePayload(number=21, approved_by="maria"),
            number=21,
            head_sha="1" * 40,
            provenance=Provenance(requested_by="maria"),
        )
        merge_ref = {"sha": "2" * 40, "approved_by": "maria"}
        await h.store.add_action(
            ActionRecord(
                action=merge_act, status=ActionStatus.EXECUTED, external_ref=merge_ref
            )
        )
        await h.emit(
            Event(
                kind=EventKind.ACTION_EXECUTED,
                repo=code_repo,
                number=21,
                payload={
                    "action_id": merge_act.id,
                    "kind": str(ActionKind.CODE_MERGE),
                    "status": str(ActionStatus.EXECUTED),
                    "ref": merge_ref,
                },
            )
        )
        grp_merge_cards = [c for cid, c in h.feishu.sent_cards if cid == grp_cid]
        assert len(grp_merge_cards) == 1
        assert "已合并" in grp_merge_cards[0]["header"]["title"]["content"]
        assert "222222222222" in grp_merge_cards[0]["elements"][0]["content"]
        assert "#21" in grp_merge_cards[0]["elements"][0]["content"]

        # 3. Service Deployed (service.deploy executed) -> sends deployed card to the same group
        h.feishu.sent_cards.clear()
        dep_act = make_action(
            ActionKind.SERVICE_DEPLOY,
            code_repo,
            ServiceDeployPayload(sha="2" * 40, approved_by="maria"),
            discriminator="dep-1",
            provenance=Provenance(requested_by="maria"),
        )
        dep_ref = {
            "sha": "2" * 40,
            "previous_sha": "0" * 40,
            "approved_by": "maria",
            "checked": "ci",
        }
        await h.store.add_action(
            ActionRecord(
                action=dep_act, status=ActionStatus.EXECUTED, external_ref=dep_ref
            )
        )
        await h.emit(
            Event(
                kind=EventKind.ACTION_EXECUTED,
                repo=code_repo,
                payload={
                    "action_id": dep_act.id,
                    "kind": str(ActionKind.SERVICE_DEPLOY),
                    "status": str(ActionStatus.EXECUTED),
                    "ref": dep_ref,
                },
            )
        )
        grp_deploy_cards = [c for cid, c in h.feishu.sent_cards if cid == grp_cid]
        assert len(grp_deploy_cards) == 1
        assert "已部署上线" in grp_deploy_cards[0]["header"]["title"]["content"]
        deploy_md = grp_deploy_cards[0]["elements"][0]["content"]
        assert "222222222222" in deploy_md
        assert "#21" in deploy_md

        # 4. Subsequent deploy does NOT re-notify already-deployed PR #21
        h.feishu.sent_cards.clear()
        await h.emit(
            Event(
                kind=EventKind.ACTION_EXECUTED,
                repo=code_repo,
                payload={
                    "action_id": dep_act.id,
                    "kind": str(ActionKind.SERVICE_DEPLOY),
                    "status": str(ActionStatus.EXECUTED),
                    "ref": dep_ref,
                },
            )
        )
        assert [c for cid, c in h.feishu.sent_cards if cid == grp_cid] == []

        # 5. DM-originated improve PR does NOT send any group cards
        h.feishu.sent_cards.clear()
        dm_act = make_action(
            ActionKind.CODE_PR,
            code_repo,
            CodePrPayload(
                branch="am/self/dm-only-22",
                title="feat: dm only",
                body="details",
                patch="diff",
                requested_by="maria",
                approved_by="maria",
                thread_id=dm_thread.id,
            ),
            discriminator="si-dm-22",
            provenance=Provenance(requested_by="maria"),
        )
        dm_ref = {"pr": 22, "url": f"https://github.com/{code_repo}/pull/22"}
        await h.store.add_action(
            ActionRecord(
                action=dm_act, status=ActionStatus.EXECUTED, external_ref=dm_ref
            )
        )
        await h.emit(
            Event(
                kind=EventKind.ACTION_EXECUTED,
                repo=code_repo,
                payload={
                    "action_id": dm_act.id,
                    "kind": str(ActionKind.CODE_PR),
                    "status": str(ActionStatus.EXECUTED),
                    "ref": dm_ref,
                },
            )
        )
        assert h.feishu.sent_cards == []

        # 6. Post-restart _confirm_deploy fallback delivers deploy card if restart
        #    interrupted pre-shutdown delivery.
        class _ConfirmingUpdater(FakeUpdater):
            def __init__(self) -> None:
                super().__init__()
                self.record: dict[str, Any] | None = {
                    "sha": "3" * 40,
                    "previous_sha": "2" * 40,
                    "rolled_back": False,
                }

            async def confirm(self) -> dict[str, Any] | None:
                rec = self.record
                self.record = None
                return rec

        h.service.a.updater = _ConfirmingUpdater()
        await h.store.set_state(
            FEISHU_SELF_IMPROVE_GROUPS_KEY,
            [
                {
                    "repo": code_repo,
                    "pr_number": 23,
                    "pr_url": f"https://github.com/{code_repo}/pull/23",
                    "title": "feat: fallback after restart",
                    "requested_by": "maria",
                    "thread_id": grp_thread.id,
                    "group_repo": REPO,
                    "feishu_chat_id": grp_cid,
                    "opened_at": h.clock.now().isoformat(),
                    "merged_at": h.clock.now().isoformat(),
                    "merge_sha": "3" * 40,
                    "deployed_at": None,
                    "deploy_sha": None,
                }
            ],
        )
        h.feishu.sent_cards.clear()
        await h.service._confirm_deploy()
        await h.settle()
        fallback_cards = [c for cid, c in h.feishu.sent_cards if cid == grp_cid]
        assert len(fallback_cards) == 1
        assert "#23" in fallback_cards[0]["elements"][0]["content"]
        assert "333333333333" in fallback_cards[0]["elements"][0]["content"]

        # 7. Group-originated self_improve failure also notifies the originating group
        h.feishu.sent_cards.clear()
        fail_job = Job(
            key="self_improve:grp_fail",
            playbook="self_improve",
            status=JobStatus.FAILED,
            error="checks still fail after 5 tries: tests",
            events=[
                {
                    "payload": {
                        "command": "improve",
                        "by": "maria",
                        "request": "改进群聊反馈",
                        "thread_id": grp_thread.id,
                    }
                }
            ],
        )
        await h.store.upsert_job(fail_job)
        await h.emit(
            Event(
                kind=EventKind.JOB_FINISHED,
                payload={
                    "job": fail_job.id,
                    "playbook": "self_improve",
                    "status": "failed",
                },
            )
        )
        fail_cards = [c for cid, c in h.feishu.sent_cards if cid == grp_cid]
        assert len(fail_cards) == 1
        assert "未能完成" in fail_cards[0]["header"]["title"]["content"]
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_notifications_web_parity_buttons_callbacks_and_text_commands(
    tmp_path: Path,
) -> None:
    """Verify full Web UI parity in Feishu notifications and interactive callbacks:
    1. fix_ci completion card includes changed files, proposal ID, and buttons to
       push to branch as me / open fix PR as me / reject (plus 0-LLM text fallback).
    2. pr.fix execution completion sends a follow-up confirmation DM with pushed SHA / PR URL.
    3. review completion card includes verdict, inline count, and post-as-me / post-as-service buttons.
    4. agent question card includes detail/paths and clickable option buttons (+ text fallback).
    5. schedulable CI card buttons (schedule_merge) arm the PR directly via card.action.trigger."""
    from auto_maintainer.domain.actions import (
        FixPrPayload,
        InlineComment,
        Proposal,
        ProposalState,
        ReviewPostPayload,
    )
    from auto_maintainer.domain.agents import (
        AgentQuestion,
        QuestionKind,
        QuestionOption,
    )
    from auto_maintainer.domain.settings import UserToken
    from auto_maintainer.domain.snapshot import Review, ReviewEventState

    h = await Harness.create(
        tmp_path,
        layer={"labels": {"roles": {"ci_gate": "run-ci"}}},
    )
    try:
        h.service.settings.owner = "maria"
        h.service.settings.code_repo = REPO
        h.service.settings.base_url = "https://am.example.com"
        h.service.info.base_url = "https://am.example.com"
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        pr = make_pr(
            number=77,
            title="Fix flaky scheduler test",
            author="alice",
            reviews=[
                Review(
                    id=1,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=h.clock.now(),
                )
            ],
        )
        h.forge.put_pr(pr)
        await h.store.save_snapshot(pr)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        async def _click(val: dict[str, Any], oid: str = "ou_maria") -> dict[str, Any]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                r = await client.post(
                    "/webhooks/feishu",
                    json={
                        "header": {"event_type": "card.action.trigger"},
                        "event": {
                            "operator": {"open_id": oid},
                            "action": {"value": val},
                        },
                    },
                )
                assert r.status_code == 200
                return r.json()

        # 1. fix_ci finished with pending pr.fix proposal -> rich card + push/open-PR/reject buttons!
        fix_job = Job(
            key="fix_ci:acme/widget#77:1",
            playbook="fix_ci",
            repo=REPO,
            number=77,
            status=JobStatus.DONE,
            events=[{"payload": {"by": "maria", "command": "fix_ci"}}],
        )
        await h.store.upsert_job(fix_job)
        fix_act = make_action(
            ActionKind.PR_FIX,
            REPO,
            FixPrPayload(
                title="fix(ci): guard empty batch in scheduler",
                body="Avoids ZeroDivisionError when batch is empty.",
                patch="diff --git a/sched.py b/sched.py\n--- a/sched.py\n+++ b/sched.py\n",
                base_sha=pr.head_sha,
                target="pr",
                files=["src/sched.py", "tests/test_sched.py"],
                requested_by="maria",
            ),
            number=77,
            head_sha=pr.head_sha,
            discriminator="fix-ci-1",
            draft_for="maria",
            provenance=Provenance(job_id=fix_job.id, requested_by="maria"),
        )
        await h.store.add_action(
            ActionRecord(action=fix_act, status=ActionStatus.PROPOSED)
        )
        fix_prop = Proposal(
            action_id=fix_act.id,
            repo=REPO,
            state=ProposalState.PENDING,
            requested_by="maria",
        )
        await h.store.add_proposal(fix_prop)

        h.feishu.sent_user_cards.clear()
        await h.emit(
            Event(
                kind=EventKind.JOB_FINISHED,
                repo=REPO,
                number=77,
                payload={"job": fix_job.id, "playbook": "fix_ci", "status": "done"},
            )
        )
        assert len(h.feishu.sent_user_cards) == 1
        fix_card = h.feishu.sent_user_cards[0][1]
        md = fix_card["elements"][0]["content"]
        assert "fix(ci): guard empty batch in scheduler" in md
        assert "`src/sched.py`" in md
        assert fix_prop.id in md
        action_blocks = [el for el in fix_card["elements"] if el.get("tag") == "action"]
        assert len(action_blocks) == 1
        btns = action_blocks[0]["actions"]
        btn_vals = [b["value"] for b in btns]
        assert any(
            v.get("am_action") == "approve_proposal"
            and v.get("target") == "branch"
            and v.get("as_me") is True
            for v in btn_vals
        )
        assert any(
            v.get("am_action") == "approve_proposal"
            and v.get("target") == "pr"
            and v.get("as_me") is True
            for v in btn_vals
        )
        assert any(v.get("am_action") == "reject_proposal" for v in btn_vals)

        # Clicking "Push to branch as me" BEFORE signing in with GitHub -> clear error toast!
        push_btn = next(v for v in btn_vals if v.get("target") == "branch")
        no_tok = await _click(push_btn)
        assert no_tok["toast"]["type"] == "error"
        assert "GitHub" in no_tok["toast"]["content"]

        # After signing in with GitHub, clicking "Push to branch as me" merges target="branch"
        # onto existing FixPrPayload and approves with post_as="maria"!
        await h.service.a.user_tokens.set("maria", UserToken(token="tok-maria"))  # type: ignore[union-attr]
        ok_push = await _click(push_btn)
        assert ok_push["toast"]["type"] == "success", ok_push
        updated_prop = await h.store.get_proposal(fix_prop.id)
        assert updated_prop is not None and updated_prop.state != ProposalState.PENDING
        updated_rec = await h.store.get_action(fix_act.id)
        assert updated_rec is not None
        assert updated_rec.post_as == "maria"
        assert updated_rec.action.payload["target"] == "branch"
        assert "sched.py" in updated_rec.action.payload["patch"]

        # 1b. Second pr.fix approved via 0-LLM instant text command: "开PR prop_xxx"
        fix_act2 = make_action(
            ActionKind.PR_FIX,
            REPO,
            FixPrPayload(
                title="fix(ci): handle timeout",
                body="Adds retry guard.",
                patch="diff --git a/a.py b/a.py\n",
                base_sha=pr.head_sha,
                target="branch",
                files=["src/a.py"],
                requested_by="maria",
            ),
            number=77,
            head_sha=pr.head_sha,
            discriminator="fix-ci-2",
            draft_for="maria",
            provenance=Provenance(requested_by="maria"),
        )
        await h.store.add_action(
            ActionRecord(action=fix_act2, status=ActionStatus.PROPOSED)
        )
        fix_prop2 = Proposal(
            action_id=fix_act2.id,
            repo=REPO,
            state=ProposalState.PENDING,
            requested_by="maria",
        )
        await h.store.add_proposal(fix_prop2)
        llm_calls = 0

        def _no_llm(_task: Any) -> AgentResult:
            nonlocal llm_calls
            llm_calls += 1
            return AgentResult(runtime="fake", ok=True, structured={"reply": "x"})

        h.runner.on(TaskKind.CHAT, _no_llm)
        r_txt = await handle_feishu_message(
            h.service,
            app.state.records,
            message_id="om_fix_open_pr",
            chat_id="oc_dm_maria",
            sender_open_id="ou_maria",
            text=f"开PR {fix_prop2.id}",
            chat_type="p2p",
        )
        assert llm_calls == 0
        assert r_txt["ok"] is True
        rec2 = await h.store.get_action(fix_act2.id)
        assert rec2 is not None
        assert rec2.post_as == "maria"
        assert rec2.action.payload["target"] == "pr"
        assert rec2.action.payload["draft"] is False

        # 2. Both approved pr.fix actions execute through the real actuator and send
        #    Feishu confirmation DMs (one pushed to branch, one opened as a fix PR)!
        await h.service.actuator.drain()
        await h.settle()
        confirm_titles = [
            c["header"]["title"]["content"] for _, c in h.feishu.sent_user_cards
        ]
        assert any("修复已推送" in t for t in confirm_titles), confirm_titles
        assert any("已创建修复 PR" in t for t in confirm_titles), confirm_titles

        # 3. review finished with pending review.post -> buttons to post as me / service / reject!
        rev_job = Job(
            key="review:acme/widget#77:1",
            playbook="review",
            repo=REPO,
            number=77,
            status=JobStatus.DONE,
            events=[{"payload": {"by": "maria"}}],
        )
        await h.store.upsert_job(rev_job)
        rev_act = make_action(
            ActionKind.REVIEW_POST,
            REPO,
            ReviewPostPayload(
                body="Looks solid overall, one minor edge case.",
                event="COMMENT",
                recommendation="ready",
                comments=[
                    InlineComment(
                        path="src/sched.py", line=12, body="Check empty list."
                    )
                ],
            ),
            number=77,
            head_sha=pr.head_sha,
            discriminator="rev-1",
            draft_for="maria",
            provenance=Provenance(job_id=rev_job.id, requested_by="maria"),
        )
        await h.store.add_action(
            ActionRecord(action=rev_act, status=ActionStatus.PROPOSED)
        )
        rev_prop = Proposal(
            action_id=rev_act.id,
            repo=REPO,
            state=ProposalState.PENDING,
            requested_by="maria",
        )
        await h.store.add_proposal(rev_prop)
        h.feishu.sent_user_cards.clear()
        await h.emit(
            Event(
                kind=EventKind.JOB_FINISHED,
                repo=REPO,
                number=77,
                payload={"job": rev_job.id, "playbook": "review", "status": "done"},
            )
        )
        rev_card = h.feishu.sent_user_cards[0][1]
        assert "1 条行内评论" in rev_card["elements"][0]["content"]
        rev_btns = [
            b["value"]
            for el in rev_card["elements"]
            if el.get("tag") == "action"
            for b in el["actions"]
        ]
        svc_btn = next(
            v
            for v in rev_btns
            if v.get("am_action") == "approve_proposal" and v.get("as_me") is False
        )
        res_rev = await _click(svc_btn)
        assert res_rev["toast"]["type"] == "success", res_rev

        # 4. Agent question card carries detail + clickable option buttons -> answering works!
        q = AgentQuestion(
            id="q_test_perm",
            kind=QuestionKind.PERMISSION,
            title="Run pytest on tests/",
            detail="uv run pytest tests/test_sched.py",
            paths=["tests/test_sched.py"],
            options=[
                QuestionOption(id="opt_allow", label="Allow once", kind="allow"),
                QuestionOption(id="opt_deny", label="Deny", kind="deny"),
            ],
            runtime="claude-code",
            repo=REPO,
            pr=77,
            asked_for="maria",
        )
        await h.store.save_question(q)
        h.feishu.sent_user_cards.clear()
        await h.emit(
            Event(
                kind=EventKind.QUESTION_ASKED,
                repo=REPO,
                number=77,
                payload={"id": q.id, "asked_for": "maria", "title": q.title},
            )
        )
        q_card = h.feishu.sent_user_cards[0][1]
        assert "uv run pytest tests/test_sched.py" in q_card["elements"][0]["content"]
        q_btns = [
            b["value"]
            for el in q_card["elements"]
            if el.get("tag") == "action"
            for b in el["actions"]
        ]
        allow_btn = next(
            v
            for v in q_btns
            if v.get("am_action") == "answer_question" and v.get("allow") is True
        )
        q_res = await _click(allow_btn)
        assert q_res["toast"]["type"] == "success", q_res
        answered = await h.store.get_question(q.id)
        assert answered is not None and answered.answer is not None
        assert answered.answer.allow is True
        assert answered.answer.option_id == "opt_allow"

        # 5. Clicking schedule_merge button from a CI notification arms the PR directly!
        pr_ready = make_pr(
            number=78,
            title="Ready PR for merge schedule",
            author="alice",
            reviews=[
                Review(
                    id=2,
                    author="maria",
                    state=ReviewEventState.APPROVED,
                    submitted_at=h.clock.now(),
                )
            ],
        )
        h.forge.put_pr(pr_ready)
        await h.store.save_snapshot(pr_ready)
        sched_res = await _click(
            {"am_action": "schedule_merge", "repo": REPO, "number": 78}
        )
        assert sched_res["toast"]["type"] == "success", sched_res
        arm = await h.store.get_arm(REPO, 78)
        assert arm is not None and arm.armed_by == "maria"

        # 6. Clicking schedule_merge again (or with stringified number) returns a friendly
        # info toast instead of a raw 409 error!
        sched_again = await _click(
            {"am_action": "schedule_merge", "repo": REPO, "number": "78"}
        )
        assert sched_again["toast"]["type"] == "info", sched_again
        assert "已在合并调度队列中" in sched_again["toast"]["content"]
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_card_timeout_falls_back_to_async_followup_and_local_sender_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slow Feishu card actions (>1.8s) must reply within Feishu's 3s callback limit
    with an info toast, deduplicate retries, deliver the final result as a follow-up
    card, and resolve bound senders from SQLite without calling get_user_info."""
    import asyncio

    from auto_maintainer.web import feishu_bot as fb

    h = await Harness.create(tmp_path)
    try:
        h.service.settings.base_url = "https://am.example.com"
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )

        # 1. Bound open_id resolves purely from local SQLite (0 get_user_info HTTP calls)
        get_info_calls: list[str] = []

        async def _spy_user_info(oid: str) -> dict[str, Any]:
            get_info_calls.append(oid)
            return {}

        monkeypatch.setattr(h.feishu, "get_user_info", _spy_user_info)
        login, _, _ = await fb.resolve_feishu_sender(h.service, "ou_maria")
        assert login == "maria"
        assert get_info_calls == []

        # 2. Slow card action exceeds inline timeout -> returns info toast immediately,
        # deduplicates retry event_id, and delivers final success card asynchronously!
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        monkeypatch.setattr(fb, "CARD_CALLBACK_INLINE_TIMEOUT", 0.05)
        run_count = 0

        async def _slow_handle(
            _app: Any, _service: Any, _val: dict[str, Any], _oid: str
        ) -> dict[str, Any]:
            nonlocal run_count
            run_count += 1
            await asyncio.sleep(0.15)
            return {
                "toast": {
                    "type": "success",
                    "content": "已将 #91 加入合并调度队列",
                }
            }

        monkeypatch.setattr(fb, "_handle_card_action", _slow_handle)
        h.feishu.sent_user_cards.clear()

        payload = {
            "schema": "2.0",
            "header": {
                "event_id": "evt_card_slow_91",
                "event_type": "card.action.trigger",
            },
            "event": {
                "operator": {"open_id": "ou_maria"},
                "context": {
                    "open_chat_id": "oc_dm_maria",
                    "open_message_id": "om_card_91",
                },
                "action": {
                    "value": {
                        "am_action": "schedule_merge",
                        "repo": REPO,
                        "number": 91,
                    }
                },
            },
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            r1 = await c.post("/webhooks/feishu", json=payload)
            assert r1.status_code == 200
            body1 = r1.json()
            assert body1["toast"]["type"] == "info"
            assert "正在处理" in body1["toast"]["content"]

            # Duplicate Feishu retry with same event_id does NOT double-execute
            r2 = await c.post("/webhooks/feishu", json=payload)
            assert r2.status_code == 200
            assert r2.json()["toast"]["type"] == "info"

            # Wait for the background task to complete and deliver follow-up DM card
            await asyncio.sleep(0.25)

        assert run_count == 1
        assert len(h.feishu.sent_user_cards) == 1
        dest, card = h.feishu.sent_user_cards[0]
        assert dest == "ou_maria"
        assert "已将 #91 加入合并调度队列" in card["elements"][0]["content"]
    finally:
        await h.close()
