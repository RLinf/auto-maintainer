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

"""Security tests for the Feishu group membership access gate.

Users who are NOT in the configured/known Feishu group(s) (and are not the
service owner / service admin) must not see any Feishu-related content,
including Roadmap, Mainlines, Scrum board, Feishu docs/settings, PR mainline
tags, roadmap memory files, or Feishu-linked group chat threads — even if they
hold GitHub ADMIN permission on the target repository.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from auto_maintainer.domain.dispatch import MemberDispatchProfile
from auto_maintainer.domain.mainlines import (
    FeishuFetchedDoc,
    FeishuSourceConfig,
    Mainline,
    MainlineDeliverable,
    MainlineRoadmap,
    dump_mainlines_yaml,
)
from auto_maintainer.domain.memory import MemoryChange, Tier
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.records import ChatMessage, ChatThread
from auto_maintainer.profiles.knowledge import mainlines_path
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app
from auto_maintainer.web.feishu_access import invalidate_feishu_group_cache

REPO = "acme/widget"
CODE_REPO = "acme/auto-maintainer"
CHAT_ID = "oc_rlinf_team_group"
DOC_URL = "https://infinigence.feishu.cn/docx/SecretPlan001"


@contextlib.asynccontextmanager
async def _client(app, login: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as c:
        await c.get(f"/auth/dev?login={login}")
        c.headers["x-am-csrf"] = c.cookies.get("am_csrf") or ""
        yield c


async def _seed_feishu_world(h: Harness) -> tuple[str, str]:
    """Seed owner (maria), Feishu member (alice), former member (former), and
    non-Feishu GitHub admin (outsider), plus roadmap, Scrum, Feishu docs, and
    a Feishu-linked group chat thread."""
    h.service.settings.code_repo = CODE_REPO
    h.service.settings.owner = "maria"
    h.forge.set_permission(CODE_REPO, "maria", Permission.ADMIN)

    # Everyone has GitHub access on the target repo; outsider even has ADMIN!
    h.forge.set_permission(REPO, "maria", Permission.ADMIN)
    h.forge.set_permission(REPO, "alice", Permission.WRITE)
    h.forge.set_permission(REPO, "former", Permission.WRITE)
    h.forge.set_permission(REPO, "outsider", Permission.ADMIN)

    h.feishu.app_configured = True
    h.feishu.webhook_configured = True
    h.feishu.chat_members[CHAT_ID] = [
        {"open_id": "ou_alice", "name": "Alice"},
    ]
    await h.store.set_state(
        "feishu_known_chats",
        [{"chat_id": CHAT_ID, "last_seen_at": "2026-12-11T00:00:00Z"}],
    )

    # Bindings: alice is in the group; former has an old open_id no longer in group;
    # maria (owner) intentionally has NO Feishu binding; outsider has NO binding.
    await h.store.save_member_dispatch(
        MemberDispatchProfile(repo=REPO, login="alice", feishu_open_id="ou_alice")
    )
    await h.store.save_member_dispatch(
        MemberDispatchProfile(repo=REPO, login="former", feishu_open_id="ou_former")
    )

    h.feishu.docs["SecretPlan001"] = FeishuFetchedDoc(
        source_id="src_secret",
        title="Internal Q4 Roadmap",
        kind="docx",
        revision="1",
        markdown="# Secret Internal Strategy\n- Confidential milestone",
    )

    roadmap = MainlineRoadmap(
        sources=[
            FeishuSourceConfig(
                id="src_secret",
                title="Internal Q4 Roadmap",
                url=DOC_URL,
                kind="docx",
                role="scrum",
                signals=["plan", "scrum"],
                enabled=True,
            )
        ],
        mainlines=[
            Mainline(
                id="ml_secret",
                title="Confidential VLA Launch",
                priority="P0",
                deliverables=[
                    MainlineDeliverable(
                        id="d1",
                        title="Private Benchmark",
                        linked_prs=[101],
                    )
                ],
            )
        ],
    )
    ml_path = mainlines_path(REPO)
    h.memory.files[ml_path] = dump_mainlines_yaml(roadmap)
    h.memory.files[f"repos/{REPO}/knowledge/architecture.md"] = "# Public arch notes\n"

    mem_change = MemoryChange(
        tier=Tier.T2,
        title="Update confidential roadmap",
        files={ml_path: dump_mainlines_yaml(roadmap)},
        repos=[REPO],
        author="maria",
    )
    await h.store.save_memory_change(mem_change)

    pr = make_pr(number=101, title="feat: vla pipeline", author="alice")
    h.forge.prs[(REPO, 101)] = pr
    await h.store.save_snapshot(pr)

    # Feishu-linked group thread
    grp = ChatThread(
        id=f"feishu_grp_{CHAT_ID}",
        owner="maria",
        kind="group",
        feishu_chat_id=CHAT_ID,
        title="Internal Feishu Group",
        repo=REPO,
    )
    await h.store.save_thread(grp)
    await h.store.add_message(
        ChatMessage(
            thread_id=grp.id,
            role="user",
            author="alice",
            text="Internal Feishu discussion",
        )
    )
    invalidate_feishu_group_cache(h.store)
    return mem_change.id, grp.id


@pytest.mark.asyncio
async def test_non_feishu_users_blocked_from_all_feishu_and_roadmap_surfaces(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path)
    try:
        mem_change_id, grp_thread_id = await _seed_feishu_world(h)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        ml_path = mainlines_path(REPO)

        # 1. Outsider (even with GitHub ADMIN!) and former group member are blocked everywhere
        for blocked_login in ("outsider", "former"):
            async with _client(app, blocked_login) as c:
                me = await c.get("/api/me")
                assert me.status_code == 200
                assert me.json()["can_see_feishu"] is False

                acc_me = await c.get("/api/access/me")
                assert acc_me.status_code == 200
                assert acc_me.json()["can_see_feishu"] is False
                assert acc_me.json()["feishu_configured"] is False

                # Scrum, Mainlines, Feishu settings, and Feishu doc endpoints -> 403
                for url in (
                    f"/api/repos/{REPO}/scrum",
                    f"/api/repos/{REPO}/mainlines",
                    "/api/settings/feishu",
                    "/api/settings/feishu/me",
                    f"/api/feishu/docs?repo={REPO}",
                    f"/api/feishu/doc?url={quote(DOC_URL, safe='')}",
                ):
                    r = await c.get(url)
                    assert r.status_code == 403, f"{blocked_login} GET {url}: {r.text}"

                # Mutation endpoints -> 403
                assert (
                    await c.put(
                        f"/api/prs/{REPO}/101/mainline",
                        json={"mainline_id": "ml_secret"},
                    )
                ).status_code == 403
                assert (
                    await c.put(
                        "/api/settings/feishu/me",
                        json={"prefs": {"enabled": True}},
                    )
                ).status_code == 403
                assert (
                    await c.post("/api/settings/feishu/me/test", json={})
                ).status_code == 403
                assert (
                    await c.post(f"/api/repos/{REPO}/dispatch/plan", json={})
                ).status_code == 403
                assert (
                    await c.put(
                        f"/api/repos/{REPO}/dispatch/digest-config",
                        json={"enabled": True, "chat_id": CHAT_ID},
                    )
                ).status_code == 403
                assert (
                    await c.post(
                        f"/api/repos/{REPO}/dispatch/send-digest",
                        json={"kind": "digest"},
                    )
                ).status_code == 403
                assert (
                    await c.post(
                        f"/api/repos/{REPO}/dispatch/feishu-sync-members",
                        json={"chat_id": CHAT_ID},
                    )
                ).status_code == 403

                # PR list & detail succeed, but mainline is completely redacted
                prs_r = await c.get(f"/api/prs?repo={REPO}")
                assert prs_r.status_code == 200
                rows = prs_r.json()
                assert len(rows) == 1
                assert rows[0]["mainline"] is None

                pr_r = await c.get(f"/api/prs/{REPO}/101")
                assert pr_r.status_code == 200
                assert pr_r.json()["mainline"] is None

                # Dispatch view redacts Feishu open_ids, mainlines, digest_config, sprint_plan
                disp_r = await c.get(f"/api/repos/{REPO}/dispatch")
                assert disp_r.status_code == 200
                disp = disp_r.json()
                assert disp["feishu_configured"] is False
                assert disp["digest_config"] == {}
                assert disp["digest_preview"] == ""
                assert disp["sprint_plan"] is None
                assert all(w["feishu_open_id"] == "" for w in disp["workloads"])
                assert all(p["mainline"] is None for p in disp["unstaffed_prs"])
                assert all(p["mainline"] is None for p in disp["assigned_prs"])

                # Memory browser hides roadmap/mainlines.yaml and its changes
                tree_r = await c.get("/api/memory/tree")
                assert tree_r.status_code == 200
                assert ml_path not in tree_r.json()
                assert f"repos/{REPO}/knowledge/architecture.md" in tree_r.json()

                file_r = await c.get(f"/api/memory/file?path={quote(ml_path, safe='')}")
                assert file_r.status_code == 403

                mchanges = await c.get("/api/memory/changes")
                assert mchanges.status_code == 200
                assert all(ch["id"] != mem_change_id for ch in mchanges.json())
                assert (
                    await c.get(f"/api/memory/changes/{mem_change_id}")
                ).status_code == 404

                # Feishu-linked group chat thread is invisible & unjoinable
                threads_r = await c.get("/api/chat/threads")
                assert threads_r.status_code == 200
                assert all(th["id"] != grp_thread_id for th in threads_r.json())
                assert (
                    await c.get(f"/api/chat/threads/{grp_thread_id}/messages")
                ).status_code == 404
                assert (
                    await c.post(
                        "/api/chat/threads",
                        json={
                            "kind": "group",
                            "title": "Sneak in",
                            "repo": REPO,
                            "feishu_chat_id": CHAT_ID,
                        },
                    )
                ).status_code == 403

        # 2. Anti-spoofing: outsider CANNOT self-assign alice's Feishu open_id (ou_alice)
        async with _client(app, "outsider") as c_out:
            spoof1 = await c_out.put(
                "/api/access/people/outsider/profile",
                json={"feishu_open_id": "ou_alice", "weekly_review_cap": 6},
            )
            assert spoof1.status_code == 403

            spoof2 = await c_out.put(
                f"/api/repos/{REPO}/dispatch/members/outsider",
                json={"feishu_open_id": "ou_alice", "weekly_review_cap": 6},
            )
            assert spoof2.status_code == 403

            # Still denied after spoofing attempt
            assert (await c_out.get("/api/me")).json()["can_see_feishu"] is False

        # 3. Verified Feishu group member (alice) and service owner (maria) get full access
        for allowed_login in ("alice", "maria"):
            async with _client(app, allowed_login) as c:
                me = await c.get("/api/me")
                assert me.status_code == 200
                assert me.json()["can_see_feishu"] is True

                assert (await c.get(f"/api/repos/{REPO}/scrum")).status_code == 200
                assert (await c.get(f"/api/repos/{REPO}/mainlines")).status_code == 200
                assert (await c.get("/api/settings/feishu/me")).status_code == 200
                assert (await c.get(f"/api/feishu/docs?repo={REPO}")).status_code == 200
                assert (
                    await c.get(f"/api/feishu/doc?url={quote(DOC_URL, safe='')}")
                ).status_code == 200

                pr_r = await c.get(f"/api/prs/{REPO}/101")
                assert pr_r.status_code == 200
                assert pr_r.json()["mainline"]["mainline_id"] == "ml_secret"

                tree_r = await c.get("/api/memory/tree")
                assert ml_path in tree_r.json()
                assert (
                    await c.get(f"/api/memory/file?path={quote(ml_path, safe='')}")
                ).status_code == 200

                threads_r = await c.get("/api/chat/threads")
                assert any(th["id"] == grp_thread_id for th in threads_r.json())
                assert (
                    await c.get(f"/api/chat/threads/{grp_thread_id}/messages")
                ).status_code == 200

        # 4. Live revocation: removing alice from the Feishu group revokes access
        h.feishu.chat_members[CHAT_ID] = []
        invalidate_feishu_group_cache(h.store)
        async with _client(app, "alice") as c_alice:
            assert (await c_alice.get("/api/me")).json()["can_see_feishu"] is False
            assert (await c_alice.get(f"/api/repos/{REPO}/scrum")).status_code == 403
            assert (
                await c_alice.get(f"/api/repos/{REPO}/mainlines")
            ).status_code == 403
    finally:
        await h.close()


@pytest.mark.asyncio
async def test_feishu_access_api_fallback_and_non_feishu_deployment(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path)
    try:
        await _seed_feishu_world(h)
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)

        # Warm the persisted member cache via alice
        async with _client(app, "alice") as c_alice:
            assert (await c_alice.get("/api/me")).json()["can_see_feishu"] is True

        # Simulate transient Feishu list_chat_members API failure:
        # cached member alice keeps access; outsider stays denied.
        async def _boom(_cid: str):
            raise RuntimeError("feishu 503")

        h.feishu.list_chat_members = _boom  # type: ignore[method-assign]
        invalidate_feishu_group_cache(h.store)

        async with _client(app, "alice") as c_alice:
            assert (await c_alice.get("/api/me")).json()["can_see_feishu"] is True
        async with _client(app, "outsider") as c_out:
            assert (await c_out.get("/api/me")).json()["can_see_feishu"] is False

        # If persisted cache is also empty and Feishu API fails -> fail closed!
        await h.store.set_state("feishu_group_members_cache", {})
        invalidate_feishu_group_cache(h.store)
        async with _client(app, "alice") as c_alice:
            assert (await c_alice.get("/api/me")).json()["can_see_feishu"] is False

        # Non-Feishu deployment (app_configured=False) allows normal repo viewers
        h.feishu.app_configured = False
        async with _client(app, "outsider") as c_out:
            assert (await c_out.get("/api/me")).json()["can_see_feishu"] is True
            assert (await c_out.get(f"/api/repos/{REPO}/mainlines")).status_code == 200
    finally:
        await h.close()
