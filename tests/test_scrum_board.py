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

"""Tests for the daily Scrum board, Feishu Scrum parser/renderer, section write-back
with revision conflict detection, and mainline timeline/progress updates."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx

from auto_maintainer.domain.dispatch import MemberDispatchProfile
from auto_maintainer.domain.mainlines import (
    FeishuFetchedDoc,
    FeishuSourceConfig,
    Mainline,
    MainlineDeliverable,
    MainlineRoadmap,
    dump_mainlines_yaml,
)
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.domain.scrum import (
    format_feishu_date_heading,
    parse_feishu_scrum_markdown,
    render_feishu_scrum_day_lines,
)
from auto_maintainer.domain.snapshot import PrState, Review, ReviewEventState
from auto_maintainer.playbooks.mainline_sync import DOC_CACHE_STATE
from auto_maintainer.profiles.knowledge import mainlines_path
from auto_maintainer.testing.fakes import make_pr
from auto_maintainer.testing.harness import Harness
from auto_maintainer.web.app import create_app

REPO = "acme/widget"
SAMPLE_SCRUM_MD = """# Release
Release manager：@ou_maria
主题：**Embodied Agentic RL & Multi-Robot**
Code freeze date: 2027.1.25, release date: 2027.2.17
##### 时间（milestone）：
- 2027-01-20 Feature Freeze

# PR
#### **widget**
- https://github.com/acme/widget/pull/101

# 2026.12.11
##### **Scrum **
1. **SOTA算法复现与研发** @ou_maria
1. **VLA Scaling**
1. 20k episodes 训 1ep 成功率 83.3% @ou_bob
1. https://github.com/acme/widget/pull/102 review ing，待修改
1. TODO
1. 跑异构环境的并行训练
"""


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


def test_parse_and_render_feishu_scrum_markdown() -> None:
    roadmap = MainlineRoadmap(
        mainlines=[
            Mainline(
                id="sota_algos",
                title="SOTA算法复现与研发",
                priority="P0",
                deliverables=[MainlineDeliverable(id="vla", title="VLA Scaling")],
            )
        ]
    )
    rel, days, prs = parse_feishu_scrum_markdown(
        SAMPLE_SCRUM_MD,
        repo=REPO,
        roadmap=roadmap,
        open_id_to_login={"ou_maria": "maria", "ou_bob": "bob"},
    )
    assert rel.release_manager == "maria"
    assert rel.theme == "Embodied Agentic RL & Multi-Robot"
    assert rel.code_freeze_date == "2027-01-25"
    assert rel.release_date == "2027-02-17"
    assert "2027-01-20 Feature Freeze" in rel.milestones
    assert prs == [101, 102]
    assert "2026-12-11" in days
    entries = days["2026-12-11"].entries
    assert len(entries) == 3
    assert entries[0].mainline_id == "sota_algos"
    assert entries[0].subtopic == "VLA Scaling"
    assert entries[0].owners == ["bob"]
    assert entries[1].pr_numbers == [102]
    assert entries[1].kind == "todo"
    assert entries[2].kind == "todo"
    assert entries[2].done is False

    blocks = render_feishu_scrum_day_lines(
        days["2026-12-11"],
        roadmap=roadmap,
        login_to_open_id={"bob": "ou_bob"},
        pr_urls={102: "https://github.com/acme/widget/pull/102"},
    )
    assert format_feishu_date_heading("2026-12-11") == "2026.12.11"
    assert any(b["kind"] == "ordered" for b in blocks)
    assert any(b["kind"] == "todo" for b in blocks)


async def test_scrum_board_crud_feishu_sync_conflict_and_mainline_progress(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.feishu.app_configured = True
        await h.service.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        await h.service.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="bob", feishu_open_id="ou_bob")
        )

        scrum_url = "https://infinigence.feishu.cn/wiki/Z8U3wQrOeiRmB4kYEV2c1CqGnub"
        roadmap = MainlineRoadmap(
            sources=[
                FeishuSourceConfig(
                    id="rlinf_scrum",
                    title="RLinf研发Scrum",
                    url=scrum_url,
                    kind="wiki",
                    role="scrum",
                    signals=["scrum", "assignment"],
                    write_back=True,
                )
            ],
            mainlines=[
                Mainline(
                    id="sota_algos",
                    title="SOTA算法复现与研发",
                    priority="P0",
                    start_date="2026-12-01",
                    target_date="2027-02-17",
                    deliverables=[
                        MainlineDeliverable(
                            id="vla", title="VLA Scaling", linked_prs=[101, 103]
                        )
                    ],
                )
            ],
        )
        h.memory.files[mainlines_path(REPO)] = dump_mainlines_yaml(roadmap)

        doc = FeishuFetchedDoc(
            source_id="rlinf_scrum",
            title="RLinf研发Scrum",
            kind="wiki",
            revision="100",
            markdown=SAMPLE_SCRUM_MD,
        )
        h.feishu.docs["Z8U3wQrOeiRmB4kYEV2c1CqGnub"] = doc
        await h.service.store.set_state(
            DOC_CACHE_STATE.format(repo=REPO, source_id="rlinf_scrum"),
            doc.model_dump(mode="json"),
        )

        now = h.clock.now()
        pr101 = make_pr(number=101, title="Add VLA scaling pipeline", author="bob")
        pr102 = make_pr(
            number=102,
            title="Merged diffusion optimization",
            author="maria",
            state=PrState.MERGED,
            updated_at=now - timedelta(hours=3),
        )
        pr103 = make_pr(
            number=103,
            title="Approved PR ready to schedule",
            author="bob",
            reviews=[
                Review(
                    id=1,
                    author="auto-maintainer[bot]",
                    state=ReviewEventState.APPROVED,
                    commit_id="a" * 40,
                    submitted_at=now - timedelta(hours=1),
                )
            ],
        )
        await h.service.store.save_snapshot(pr101)
        await h.service.store.save_snapshot(pr102)
        await h.service.store.save_snapshot(pr103)

        async with _client(h, tmp_path, "maria") as c:
            # 1. GET /scrum auto-bootstraps from cached Feishu Scrum doc and defaults to manual sync
            res = await c.get(f"/api/repos/{REPO}/scrum?date=2026-12-11")
            assert res.status_code == 200, res.text
            view = res.json()
            assert view["auto_sync_feishu"] is False
            assert view["release"]["release_manager"] == "maria"
            assert view["release"]["release_date"] == "2027-02-17"
            assert len(view["day"]["entries"]) == 3
            assert any(p["number"] == 101 and p["tracked"] for p in view["focus_prs"])

            # 2. Save updated day entries & toggle auto_sync_feishu setting
            upd_entries = [
                *view["day"]["entries"],
                {
                    "id": "sc_new1",
                    "mainline_id": "sota_algos",
                    "mainline_title": "SOTA算法复现与研发",
                    "subtopic": "Diffusion RL",
                    "text": "完成 cosmos3 回归测试 #101",
                    "kind": "progress",
                    "done": False,
                    "owners": ["maria"],
                    "pr_numbers": [101],
                },
            ]
            save_res = await c.put(
                f"/api/repos/{REPO}/scrum/day/2026-12-11",
                json={
                    "summary": "今日重点推进 VLA 与 Diffusion",
                    "entries": upd_entries,
                },
            )
            assert save_res.status_code == 200, save_res.text
            assert len(save_res.json()["day"]["entries"]) == 4

            set_res = await c.put(
                f"/api/repos/{REPO}/scrum/prefs",
                json={"auto_sync_feishu": True},
            )
            assert set_res.status_code == 200
            assert set_res.json()["auto_sync_feishu"] is True

            # 3. Generate draft for next day carries forward unfinished TODOs + recently merged PR #102
            draft_res = await c.post(
                f"/api/repos/{REPO}/scrum/day/2026-12-12/generate-draft", json={}
            )
            assert draft_res.status_code == 200, draft_res.text
            assert draft_res.json()["added"] >= 2
            texts = [e["text"] for e in draft_res.json()["day"]["entries"]]
            assert any("跑异构环境的并行训练" in t for t in texts)
            assert any("#102" in t for t in texts)

            # 4. Push to Feishu succeeds when revision matches (100 -> 101)
            push1 = await c.post(
                f"/api/repos/{REPO}/scrum/feishu/push",
                json={
                    "date": "2026-12-11",
                    "include_release": True,
                    "include_pr": True,
                    "include_day": True,
                },
            )
            assert push1.status_code == 200, push1.text
            p1 = push1.json()
            assert p1["ok"] is True
            assert p1["conflict"] is False
            assert p1["revision"] == "101"
            assert "day:2026.12.11" in p1["updated_sections"]

            # 5. External edit on Feishu (revision jumps to 105) -> conflict detected, NO overwrite!
            h.feishu.docs["Z8U3wQrOeiRmB4kYEV2c1CqGnub"] = doc.model_copy(
                update={"revision": "105"}
            )
            push_conflict = await c.post(
                f"/api/repos/{REPO}/scrum/feishu/push",
                json={"date": "2026-12-11", "force": False},
            )
            assert push_conflict.status_code == 200
            pc = push_conflict.json()
            assert pc["ok"] is False
            assert pc["conflict"] is True
            assert pc["current_revision"] == "105"

            # Force overwrite succeeds and advances revision (105 -> 106)
            push_force = await c.post(
                f"/api/repos/{REPO}/scrum/feishu/push",
                json={"date": "2026-12-11", "force": True},
            )
            assert push_force.status_code == 200
            assert push_force.json()["ok"] is True
            assert push_force.json()["revision"] == "106"

            # 6. Inline mainline progress & timeline update goes through ConfigGate and persists!
            prog_res = await c.post(
                f"/api/repos/{REPO}/mainlines/sota_algos/progress",
                json={
                    "summary": "VLA 20k episodes 达标 83.3% (#101)",
                    "date": "2026-12-11",
                    "progress_override": 65,
                    "start_date": "2026-12-01",
                    "target_date": "2027-02-17",
                    "milestones": [
                        {
                            "id": "ms_vla",
                            "title": "VLA Scaling 收敛",
                            "date": "2027-01-15",
                            "status": "in_progress",
                            "note": "",
                        }
                    ],
                    "pr_numbers": [101],
                },
            )
            assert prog_res.status_code == 200, prog_res.text
            assert prog_res.json()["applied"] is True
            ml_view = await c.get(f"/api/repos/{REPO}/mainlines")
            assert ml_view.status_code == 200
            [s] = ml_view.json()["summaries"]
            assert s["progress_pct"] == 65
            assert s["start_date"] == "2026-12-01"
            assert s["milestone_count"] == 1
            assert s["latest_update"]["summary"] == "VLA 20k episodes 达标 83.3% (#101)"
    finally:
        await h.close()
