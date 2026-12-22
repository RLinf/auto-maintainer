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
from auto_maintainer.domain.scoring import Evaluation
from auto_maintainer.domain.scrum import (
    format_feishu_date_heading,
    parse_embedded_bitable_for_repo,
    parse_feishu_scrum_markdown,
    render_feishu_scrum_day_lines,
)
from auto_maintainer.domain.snapshot import Mergeable, PrState, Review, ReviewEventState
from auto_maintainer.notify.feishu import docx_blocks_to_markdown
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
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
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

            # Verify day_diff separates carried-over items from genuinely new items on 2026-12-12
            d12_view = await c.get(f"/api/repos/{REPO}/scrum?date=2026-12-12")
            assert d12_view.status_code == 200
            diff12 = d12_view.json()["day_diff"]
            assert diff12["prev_date"] == "2026-12-11"
            assert diff12["carried_count"] >= 1
            assert diff12["new_count"] >= 1

            # Verify AI standup digest endpoint returns structured brief and caches it
            h.runner.on(
                "translate",
                lambda _t: {
                    "headline": "今日合入 #102，持续推进异构并行训练。",
                    "highlights": [
                        {
                            "mainline": "SOTA算法复现与研发",
                            "topic": "VLA Scaling",
                            "owner": "maria",
                            "summary": "合并 diffusion 优化 PR #102",
                            "pr_numbers": [102],
                        }
                    ],
                    "blockers": [],
                    "decisions": ["确认下周 feature freeze 节点"],
                },
            )
            dig_res = await c.post(
                f"/api/repos/{REPO}/scrum/day/2026-12-12/ai-digest", json={}
            )
            assert dig_res.status_code == 200, dig_res.text
            assert dig_res.json()["cached"] is False
            assert "102" in dig_res.json()["digest"]["headline"]
            # Second call hits cache
            dig_res2 = await c.post(
                f"/api/repos/{REPO}/scrum/day/2026-12-12/ai-digest", json={}
            )
            assert dig_res2.status_code == 200
            assert dig_res2.json()["cached"] is True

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


def test_docx_blocks_to_markdown_preserves_nested_indentation() -> None:
    blocks = [
        {
            "block_id": "root",
            "parent_id": "",
            "block_type": 1,
            "page": {"elements": [{"text_run": {"content": "Scrum"}}]},
        },
        {
            "block_id": "h1",
            "parent_id": "root",
            "block_type": 3,
            "heading1": {"elements": [{"text_run": {"content": "2026.12.11"}}]},
        },
        {
            "block_id": "o1",
            "parent_id": "root",
            "block_type": 13,
            "ordered": {"elements": [{"text_run": {"content": "SOTA算法复现与研发"}}]},
        },
        {
            "block_id": "o2",
            "parent_id": "o1",
            "block_type": 13,
            "ordered": {"elements": [{"text_run": {"content": "VLA Scaling"}}]},
        },
        {
            "block_id": "o3",
            "parent_id": "o2",
            "block_type": 13,
            "ordered": {"elements": [{"text_run": {"content": "20k episodes 83.3%"}}]},
        },
    ]
    md = docx_blocks_to_markdown(blocks)
    lines = md.splitlines()
    assert "1. SOTA算法复现与研发" in lines
    assert "  1. VLA Scaling" in lines
    assert "    1. 20k episodes 83.3%" in lines

    _, days, _ = parse_feishu_scrum_markdown(md, repo=REPO)
    assert "2026-12-11" in days
    entries = days["2026-12-11"].entries
    assert any(e.text == "20k episodes 83.3%" and e.indent >= 1 for e in entries)


def test_parse_embedded_bitable_for_repo_matches_correct_table() -> None:
    tables = [
        {
            "app_token": "app_other",
            "table_id": "tbl_other",
            "view_id": "vew1",
            "title": "OtherRepo Open PR Review",
            "section_heading": "other",
            "fields": [
                {"field_name": "PR Index", "type": 15},
                {
                    "field_name": "Status",
                    "type": 3,
                    "property": {"options": [{"name": "Queued"}]},
                },
                {"field_name": "Comments", "type": 1},
            ],
            "records": [
                {
                    "record_id": "rec_o1",
                    "fields": {
                        "PR Index": {"link": "https://github.com/acme/other/pull/9"},
                        "Status": "Queued",
                        "Comments": "wrong repo",
                    },
                }
            ],
        },
        {
            "app_token": "app_widget",
            "table_id": "tbl_widget",
            "view_id": "vew2",
            "title": "widget Open PR Review",
            "section_heading": "widget",
            "fields": [
                {"field_name": "PR Index", "type": 15},
                {"field_name": "PR负责人", "type": 1},
                {"field_name": "PR Summary", "type": 1},
                {"field_name": "Reviewer", "type": 1},
                {
                    "field_name": "Status",
                    "type": 3,
                    "property": {
                        "options": [
                            {"name": "Pending Review"},
                            {"name": "Under Review"},
                            {"name": "Merge Today"},
                        ]
                    },
                },
                {"field_name": "score", "type": 1},
                {"field_name": "Comments", "type": 1},
            ],
            "records": [
                {
                    "record_id": "rec_w1",
                    "fields": {
                        "PR Index": {"link": "https://github.com/acme/widget/pull/201"},
                        "PR负责人": "bob",
                        "PR Summary": "Add rollout pipeline",
                        "Reviewer": "maria",
                        "Status": "Under Review",
                        "score": "8.5",
                        "Comments": "等单测通过后今日 merge",
                    },
                }
            ],
        },
    ]
    ref, rows = parse_embedded_bitable_for_repo(tables, repo=REPO)
    assert ref is not None
    assert ref.app_token == "app_widget"
    assert ref.table_id == "tbl_widget"
    assert ref.status_options == ["Pending Review", "Under Review", "Merge Today"]
    assert len(rows) == 1
    assert rows[0].number == 201
    assert rows[0].record_id == "rec_w1"
    assert rows[0].doc_status == "Under Review"
    assert rows[0].owner_text == "bob"
    assert rows[0].reviewer_text == "maria"
    assert rows[0].note == "等单测通过后今日 merge"


async def test_scrum_board_aligns_with_embedded_bitable_and_writes_back(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.feishu.app_configured = True

        scrum_url = "https://infinigence.feishu.cn/wiki/Z8U3wQrOeiRmB4kYEV2c1CqGnub"
        roadmap = MainlineRoadmap(
            sources=[
                FeishuSourceConfig(
                    id="rlinf_scrum",
                    title="RLinf研发Scrum",
                    url=scrum_url,
                    kind="wiki",
                    role="scrum",
                    signals=["scrum"],
                    write_back=True,
                )
            ],
            mainlines=[],
        )
        h.memory.files[mainlines_path(REPO)] = dump_mainlines_yaml(roadmap)
        doc = FeishuFetchedDoc(
            source_id="rlinf_scrum",
            title="RLinf研发Scrum",
            kind="wiki",
            revision="200",
            markdown=SAMPLE_SCRUM_MD,
        )
        h.feishu.docs["Z8U3wQrOeiRmB4kYEV2c1CqGnub"] = doc
        await h.service.store.set_state(
            DOC_CACHE_STATE.format(repo=REPO, source_id="rlinf_scrum"),
            doc.model_dump(mode="json"),
        )
        h.feishu.embedded_tables["Z8U3wQrOeiRmB4kYEV2c1CqGnub"] = [
            {
                "app_token": "app_widget",
                "table_id": "tbl_widget",
                "view_id": "vew_open",
                "title": "widget Open PR Review",
                "section_heading": "widget",
                "fields": [
                    {"field_name": "PR Index", "type": 15},
                    {"field_name": "PR负责人", "type": 1},
                    {"field_name": "PR Summary", "type": 1},
                    {"field_name": "Reviewer", "type": 1},
                    {
                        "field_name": "Status",
                        "type": 3,
                        "property": {
                            "options": [
                                {"name": "Pending Review"},
                                {"name": "Under Review"},
                                {"name": "Merge Today"},
                            ]
                        },
                    },
                    {"field_name": "Comments", "type": 1},
                ],
                "records": [
                    {
                        "record_id": "rec_101",
                        "fields": {
                            "PR Index": {
                                "link": "https://github.com/acme/widget/pull/101"
                            },
                            "PR负责人": "bob",
                            "PR Summary": "VLA scaling pipeline",
                            "Reviewer": "maria",
                            "Status": "Pending Review",
                            "Comments": "2026-12-11: 等待 CI 复跑",
                        },
                    }
                ],
            }
        ]

        # Seed PR #101 (in Bitable) and PR #999 (open on GitHub, NOT in Bitable)
        await h.service.store.save_snapshot(
            make_pr(number=101, title="Add VLA scaling pipeline", author="bob")
        )
        await h.service.store.save_snapshot(
            make_pr(number=999, title="Unrelated open PR", author="charlie")
        )

        async with _client(h, tmp_path, "maria") as c:
            res = await c.get(f"/api/repos/{REPO}/scrum?date=2026-12-11")
            assert res.status_code == 200, res.text
            view = res.json()
            assert view["embedded_bitable"]["table_id"] == "tbl_widget"
            # Strictly aligned 1:1 with Bitable — PR #999 is NOT dumped into the table!
            nums = [p["number"] for p in view["focus_prs"]]
            assert nums == [101]
            assert view["focus_prs"][0]["doc_status"] == "Pending Review"
            assert view["focus_prs"][0]["note"] == "2026-12-11: 等待 CI 复跑"

            # Inline edit of Status + Comments marks row dirty while preserving record_id
            upd = [
                {
                    **view["tracked_prs"][0],
                    "doc_status": "Merge Today",
                    "note": "CI 全绿，今日合入",
                }
            ]
            put_res = await c.put(
                f"/api/repos/{REPO}/scrum/tracked-prs", json={"tracked_prs": upd}
            )
            assert put_res.status_code == 200, put_res.text
            saved_row = put_res.json()["tracked_prs"][0]
            assert saved_row["record_id"] == "rec_101"
            assert saved_row["dirty"] is True

            # Push to Feishu updates the Bitable record directly and does NOT overwrite # PR docx blocks
            push_res = await c.post(
                f"/api/repos/{REPO}/scrum/feishu/push",
                json={"date": "2026-12-11", "include_pr": True, "include_day": True},
            )
            assert push_res.status_code == 200, push_res.text
            pdata = push_res.json()
            assert pdata["ok"] is True
            assert pdata["bitable_updated"] == 1
            assert len(h.feishu.bitable_upserts) == 1
            upsert = h.feishu.bitable_upserts[0]
            assert upsert["app_token"] == "app_widget"
            assert upsert["table_id"] == "tbl_widget"
            assert upsert["record_id"] == "rec_101"
            assert upsert["fields"]["Status"] == "Merge Today"
            assert upsert["fields"]["Comments"] == "CI 全绿，今日合入"
            # Verify # PR Docx section was untouched (pr_lines=None)
            wb = h.feishu.doc_writebacks["scrum:Z8U3wQrOeiRmB4kYEV2c1CqGnub"]
            assert wb["pr_lines"] is None
    finally:
        await h.close()


async def test_scrum_table_enriches_planning_signals_and_unlisted_high_prio(
    tmp_path: Path,
) -> None:
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.feishu.app_configured = True

        roadmap = MainlineRoadmap(
            mainlines=[
                Mainline(
                    id="ml_vla",
                    title="VLA 训练主线",
                    priority="P0",
                    deliverables=[
                        MainlineDeliverable(
                            id="d1", title="RMBench SFT", linked_prs=[101, 202]
                        )
                    ],
                )
            ]
        )
        h.memory.files[mainlines_path(REPO)] = dump_mainlines_yaml(roadmap)

        # Seed #101 (internal, conflicting, marked Merge Today in Scrum table)
        # Seed #102 (external contributor, in Scrum table)
        # Seed #202 (open P0 on critical path, NOT in Scrum table -> surfaces in unlisted_high_prio)
        await h.service.store.save_snapshot(
            make_pr(
                number=101,
                title="feat(embodiment): support RMBench SFT",
                author="bob",
                author_association="COLLABORATOR",
                additions=900,
                deletions=120,
                mergeable=Mergeable.CONFLICTING,
            )
        )
        await h.service.store.save_snapshot(
            make_pr(
                number=102,
                title="docs: fix typo",
                author="community_dev",
                author_association="CONTRIBUTOR",
                additions=12,
                deletions=4,
            )
        )
        await h.service.store.save_snapshot(
            make_pr(
                number=202,
                title="fix(core): unblock distributed rollout crash",
                author="maria",
                author_association="OWNER",
                additions=180,
                deletions=40,
            )
        )
        await h.service.store.save_evaluation(
            Evaluation(
                repo=REPO,
                number=101,
                title="feat(embodiment): support RMBench SFT",
                total=78.5,
                tier="P1",
                summary="为 OpenPI 新增 RMBench SFT 训练与闭环评测流水线，补齐数据集转换脚本。",
            )
        )
        await h.service.store.save_evaluation(
            Evaluation(
                repo=REPO,
                number=202,
                title="fix(core): unblock distributed rollout crash",
                total=92.0,
                tier="P0",
                summary="修复多机 rollout 死锁问题，解除 v0.5 发布阻塞。",
            )
        )

        async with _client(h, tmp_path, "maria") as c:
            # Pin #101 (Merge Today) and #102 (Pending Review) into the Scrum table
            await c.put(
                f"/api/repos/{REPO}/scrum/tracked-prs",
                json={
                    "tracked_prs": [
                        {
                            "number": 101,
                            "doc_status": "Merge Today",
                            "note": "今日重点推进合入",
                            "priority_tag": "",
                            "pinned": True,
                        },
                        {
                            "number": 102,
                            "doc_status": "Pending Review",
                            "note": "",
                            "priority_tag": "",
                            "pinned": True,
                        },
                    ]
                },
            )
            res = await c.get(f"/api/repos/{REPO}/scrum")
            assert res.status_code == 200, res.text
            view = res.json()
            assert view["can_see_scores"] is True
            by_num = {p["number"]: p for p in view["focus_prs"]}
            # Main table strictly mirrors tracked PRs (#202 is NOT dumped in!)
            assert set(by_num.keys()) == {101, 102}

            p101 = by_num[101]
            assert p101["is_internal"] is True
            assert p101["tier"] == "P1"
            assert p101["priority_score"] == 78.5
            assert "RMBench SFT" in p101["ai_summary"]
            assert p101["size_bucket"] == "L"
            assert p101["has_drift"] is True
            assert p101["needs_attention"] is True
            assert any(a["code"] == "merge_blocked" for a in p101["alerts"])

            p102 = by_num[102]
            assert p102["is_internal"] is False
            assert p102["size_bucket"] == "XS"

            # Unlisted high-priority PR #202 surfaces cleanly in unlisted_high_prio!
            unlisted = view["unlisted_high_prio"]
            assert len(unlisted) == 1
            assert unlisted[0]["number"] == 202
            assert unlisted[0]["tier"] == "P0"
            assert "P0 高优" in unlisted[0]["reasons"]
            assert "死锁" in unlisted[0]["ai_summary"]

            # Test system-to-table status alignment endpoint:
            # Give #102 an APPROVED review (ready to merge) and mark #101 as MERGED
            now = h.clock.now()
            await h.service.store.save_snapshot(
                make_pr(
                    number=102,
                    title="docs: fix typo",
                    author="community_dev",
                    author_association="CONTRIBUTOR",
                    review_decision="APPROVED",
                    reviews=[
                        Review(
                            id=99,
                            author="maria",
                            state=ReviewEventState.APPROVED,
                            commit_id="a" * 40,
                            submitted_at=now,
                        )
                    ],
                )
            )
            await h.service.store.save_snapshot(
                make_pr(
                    number=101,
                    title="feat(embodiment): support RMBench SFT",
                    author="bob",
                    state=PrState.MERGED,
                )
            )
            res2 = await c.get(f"/api/repos/{REPO}/scrum")
            assert res2.status_code == 200
            by_num2 = {p["number"]: p for p in res2.json()["focus_prs"]}
            assert by_num2[102]["suggested_action"] == "update_status"
            assert by_num2[102]["suggested_doc_status"] == "Merge Today"
            assert by_num2[101]["suggested_action"] == "remove"

            # Batch align updates #102 to Merge Today (and keeps #101 when remove_closed=False)
            al_res = await c.post(
                f"/api/repos/{REPO}/scrum/tracked-prs/align-status",
                json={"remove_closed": False},
            )
            assert al_res.status_code == 200, al_res.text
            assert al_res.json()["updated"] == 1
            assert al_res.json()["removed"] == 0
            row102 = next(r for r in al_res.json()["tracked_prs"] if r["number"] == 102)
            assert row102["doc_status"] == "Merge Today"
            assert row102["dirty"] is True

            # Cleanup merged rows removes #101
            rm_res = await c.post(
                f"/api/repos/{REPO}/scrum/tracked-prs/align-status",
                json={"remove_closed": True},
            )
            assert rm_res.status_code == 200
            assert rm_res.json()["removed"] == 1
            assert [r["number"] for r in rm_res.json()["tracked_prs"]] == [102]
    finally:
        await h.close()


async def test_scrum_align_status_survives_large_daily_scrum_and_pr_only_bitable_push(
    tmp_path: Path,
) -> None:
    """Regression test: Scrum days with >250 bullet entries must persist and validate
    cleanly so align-status never silently loads an empty board, and PR-only Feishu
    push writes Bitable records directly without hitting Docx revision conflicts."""
    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        h.feishu.app_configured = True

        scrum_url = "https://infinigence.feishu.cn/wiki/Z8U3wQrOeiRmB4kYEV2c1CqGnub"
        roadmap = MainlineRoadmap(
            sources=[
                FeishuSourceConfig(
                    id="rlinf_scrum",
                    title="RLinf研发Scrum",
                    url=scrum_url,
                    kind="wiki",
                    role="scrum",
                    signals=["scrum"],
                    write_back=True,
                )
            ]
        )
        h.memory.files[mainlines_path(REPO)] = dump_mainlines_yaml(roadmap)

        # Build a realistic large Scrum day with 265 entries (> old 250 cap)
        many_lines = "\n".join(f"- 完成第 {i} 项训练实验验证" for i in range(1, 266))
        large_md = f"# Release\n主题：**v0.5**\n\n# 2026.12.14\n##### **Scrum**\n{many_lines}\n"
        doc = FeishuFetchedDoc(
            source_id="rlinf_scrum",
            title="RLinf研发Scrum",
            kind="wiki",
            revision="10",
            markdown=large_md,
        )
        h.feishu.docs["Z8U3wQrOeiRmB4kYEV2c1CqGnub"] = doc
        await h.service.store.set_state(
            DOC_CACHE_STATE.format(repo=REPO, source_id="rlinf_scrum"),
            doc.model_dump(mode="json"),
        )
        h.feishu.embedded_tables["Z8U3wQrOeiRmB4kYEV2c1CqGnub"] = [
            {
                "app_token": "app_widget",
                "table_id": "tbl_widget",
                "view_id": "vew_1",
                "title": "widget Open PR Review",
                "section_heading": "widget",
                "fields": [
                    {"field_name": "PR Index", "type": 15},
                    {"field_name": "PR负责人", "type": 1},
                    {"field_name": "PR Summary", "type": 1},
                    {"field_name": "Reviewer", "type": 1},
                    {
                        "field_name": "Status",
                        "type": 3,
                        "property": {
                            "options": [
                                {"name": "Pending Review"},
                                {"name": "Under Review"},
                                {"name": "Merge Today"},
                            ]
                        },
                    },
                    {"field_name": "Comments", "type": 1},
                ],
                "records": [
                    {
                        "record_id": "rec_101",
                        "fields": {
                            "PR Index": {
                                "link": "https://github.com/acme/widget/pull/101"
                            },
                            "PR负责人": "bob",
                            "PR Summary": "Reviewed PR still marked Pending",
                            "Reviewer": "maria",
                            "Status": "Pending Review",
                            "Comments": "",
                        },
                    },
                    {
                        "record_id": "rec_102",
                        "fields": {
                            "PR Index": {
                                "link": "https://github.com/acme/widget/pull/102"
                            },
                            "PR负责人": "alice",
                            "PR Summary": "Unreviewed PR marked Under Review",
                            "Reviewer": "",
                            "Status": "Under Review",
                            "Comments": "",
                        },
                    },
                ],
            }
        ]

        now = h.clock.now()
        await h.service.store.save_snapshot(
            make_pr(
                number=101,
                title="Reviewed PR",
                author="bob",
                reviews=[
                    Review(
                        id=1,
                        author="maria",
                        state=ReviewEventState.COMMENTED,
                        commit_id="a" * 40,
                        submitted_at=now,
                    )
                ],
            )
        )
        await h.service.store.save_snapshot(
            make_pr(number=102, title="Unreviewed PR", author="alice")
        )

        async with _client(h, tmp_path, "maria") as c:
            res = await c.get(f"/api/repos/{REPO}/scrum?date=2026-12-14")
            assert res.status_code == 200, res.text
            view = res.json()
            assert len(view["day"]["entries"]) == 265
            assert len(view["tracked_prs"]) == 2

            # One-click align updates BOTH rows and persists them despite 265 day entries
            al = await c.post(
                f"/api/repos/{REPO}/scrum/tracked-prs/align-status",
                json={"remove_closed": False},
            )
            assert al.status_code == 200, al.text
            adata = al.json()
            assert adata["updated"] == 2
            by_num = {r["number"]: r for r in adata["tracked_prs"]}
            assert by_num[101]["doc_status"] == "Under Review"
            assert by_num[101]["dirty"] is True
            assert by_num[102]["doc_status"] == "Pending Review"
            assert by_num[102]["dirty"] is True

            # Subsequent GET preserves aligned statuses and dirty flags
            res2 = await c.get(f"/api/repos/{REPO}/scrum?date=2026-12-14")
            assert res2.status_code == 200
            f2 = {r["number"]: r for r in res2.json()["focus_prs"]}
            assert f2[101]["doc_status"] == "Under Review"
            assert f2[101]["dirty"] is True
            assert f2[101]["suggested_action"] == ""
            assert f2[102]["doc_status"] == "Pending Review"
            assert f2[102]["dirty"] is True
            assert f2[102]["suggested_action"] == ""

            # Simulate external Docx edit (revision bump 10 -> 99); PR-only push should
            # still write Bitable records cleanly without hitting a Docx conflict!
            h.feishu.docs["Z8U3wQrOeiRmB4kYEV2c1CqGnub"] = doc.model_copy(
                update={"revision": "99"}
            )
            push = await c.post(
                f"/api/repos/{REPO}/scrum/feishu/push",
                json={
                    "date": "2026-12-14",
                    "include_release": False,
                    "include_pr": True,
                    "include_day": False,
                },
            )
            assert push.status_code == 200, push.text
            pdata = push.json()
            assert pdata["ok"] is True
            assert pdata["conflict"] is False
            assert pdata["bitable_updated"] == 2
            assert len(h.feishu.bitable_upserts) == 2
            assert "scrum:Z8U3wQrOeiRmB4kYEV2c1CqGnub" not in h.feishu.doc_writebacks

            # Corrupt a persisted day in SQLite and verify recovery preserves tracked_prs
            raw_board = await h.service.store.get_state(f"scrum_board:{REPO}")
            assert isinstance(raw_board, dict)
            raw_board["days"]["2026-12-14"]["entries"] = [
                {"id": "", "text": ""},  # invalid empty entry
                *raw_board["days"]["2026-12-14"]["entries"][:3],
            ]
            await h.service.store.set_state(f"scrum_board:{REPO}", raw_board)
            res3 = await c.get(f"/api/repos/{REPO}/scrum?date=2026-12-14")
            assert res3.status_code == 200
            v3 = res3.json()
            assert len(v3["tracked_prs"]) == 2
            assert len(v3["day"]["entries"]) == 3
    finally:
        await h.close()


def test_suggest_doc_status_prioritizes_pending_review_over_not_ready() -> None:
    from auto_maintainer.domain.review import ReviewState
    from auto_maintainer.web.scrum import _suggest_doc_status

    opts = ["未 ready / 学生 review", "排队 review", "正在 review", "今日 merge"]
    ready_pr = make_pr(number=301, title="feat: ready PR", author="bob", is_draft=False)
    sug, action, _ = _suggest_doc_status(
        ready_pr,
        doc_status="正在 review",
        status_options=opts,
        rstate=ReviewState.NEW_REVIEW,
        ci_state="",
        merge_phase="",
        armed=False,
        has_conflict=False,
    )
    assert action == "update_status"
    assert sug == "排队 review"

    draft_pr = make_pr(number=302, title="wip: draft PR", author="bob", is_draft=True)
    sug2, action2, _ = _suggest_doc_status(
        draft_pr,
        doc_status="排队 review",
        status_options=opts,
        rstate=ReviewState.NEW_REVIEW,
        ci_state="",
        merge_phase="",
        armed=False,
        has_conflict=False,
    )
    assert action2 == "update_status"
    assert sug2 == "未 ready / 学生 review"


async def test_mainline_scan_auto_syncs_scrum_and_bitable_with_zero_llm_tokens(
    tmp_path: Path,
) -> None:
    """MainlineScan refreshes Scrum days, embedded Bitable PRs, and Bitable
    assignees every SYNC_INTERVAL (30m) with ZERO LLM tokens whenever the
    Planning docs are unchanged, while preserving unpushed local edits."""
    from datetime import timedelta

    from auto_maintainer.domain.agents import TaskKind
    from auto_maintainer.domain.events import Event, EventKind
    from auto_maintainer.domain.mainlines import Mainline
    from auto_maintainer.domain.records import PersonAlias
    from auto_maintainer.domain.scrum import (
        ScrumBoardState,
        ScrumDay,
        ScrumEntry,
        ScrumTrackedPr,
        scrum_board_key,
    )
    from auto_maintainer.playbooks.mainline_sync import (
        LAST_PLAN_DIGEST_STATE,
        LAST_SYNC_STATE,
        SYNC_INTERVAL,
        _docs_fingerprint,
    )

    assert timedelta(minutes=30) == SYNC_INTERVAL

    h = await Harness.create(tmp_path)
    try:
        h.feishu.app_configured = True
        plan_url = "https://infinigence.feishu.cn/docx/PlanDocAuto1"
        scrum_url = "https://infinigence.feishu.cn/wiki/ScrumWikiAuto1"
        roadmap = MainlineRoadmap(
            sources=[
                FeishuSourceConfig(
                    id="plan_v05",
                    title="v0.5 Planning",
                    url=plan_url,
                    kind="docx",
                    role="plan",
                    signals=["plan"],
                ),
                FeishuSourceConfig(
                    id="rlinf_scrum",
                    title="研发Scrum",
                    url=scrum_url,
                    kind="wiki",
                    role="scrum",
                    signals=["scrum", "assignment"],
                ),
            ],
            mainlines=[
                Mainline(
                    id="core_track",
                    title="核心主线",
                    objective="稳定性与性能优化",
                    priority="P0",
                    status="active",
                )
            ],
        )
        h.memory.files[mainlines_path(REPO)] = dump_mainlines_yaml(roadmap)
        await h.service.store.save_snapshot(
            make_pr(number=101, title="PR 101", author="alice")
        )
        await h.service.store.save_snapshot(
            make_pr(number=102, title="PR 102", author="bob")
        )
        await h.service.store.save_snapshot(
            make_pr(number=103, title="PR 103", author="carol")
        )
        await h.service.store.set_alias(
            PersonAlias(alias="Bob", login="bob", set_by="maria")
        )

        plan_doc = FeishuFetchedDoc(
            source_id="plan_v05",
            title="v0.5 Planning",
            kind="docx",
            revision="1",
            markdown="# v0.5\n- Core stability",
        )
        h.feishu.docs["PlanDocAuto1"] = plan_doc
        await h.service.store.set_state(
            LAST_PLAN_DIGEST_STATE.format(repo=REPO),
            _docs_fingerprint([plan_doc]),
        )

        # Seed existing board at rev 10 with:
        # - 2026-12-18 (imported from Feishu -> safe to refresh mid-meeting edits)
        # - 2026-12-16 (locally edited by maria, unpushed -> must NOT be overwritten)
        # - PR #101 (dirty=True -> must preserve local status) & PR #102 (clean)
        initial_board = ScrumBoardState(
            repo=REPO,
            scrum_source_id="rlinf_scrum",
            last_imported_revision="10",
            last_synced_revision="10",
            days={
                "2026-12-18": ScrumDay(
                    date="2026-12-18",
                    entries=[ScrumEntry(id="e1", text="早间进展")],
                    updated_by="feishu-sync",
                    feishu_revision="10",
                ),
                "2026-12-16": ScrumDay(
                    date="2026-12-16",
                    entries=[ScrumEntry(id="e2", text="Maria 本地未推送修改")],
                    updated_by="maria",
                ),
            },
            tracked_prs=[
                ScrumTrackedPr(
                    number=101,
                    doc_status="Merge Today",
                    dirty=True,
                    pinned=True,
                ),
                ScrumTrackedPr(
                    number=102,
                    doc_status="Pending",
                    dirty=False,
                    pinned=True,
                ),
            ],
        )
        await h.service.store.set_state(
            scrum_board_key(REPO), initial_board.model_dump(mode="json")
        )

        # Feishu Scrum doc advances to rev 20 (new day 12-21 + extra line on 12-18 + edit on 12-16)
        h.feishu.docs["ScrumWikiAuto1"] = FeishuFetchedDoc(
            source_id="rlinf_scrum",
            title="研发Scrum",
            kind="wiki",
            revision="20",
            markdown=(
                "# Release\n主题：**v0.5 新主题**\n\n"
                "# 2026.12.21\n## **Scrum**\n- 新增 1221 例会同步进展\n\n"
                "# 2026.12.18\n## **Scrum**\n- 早间进展\n- 下午补充进展\n\n"
                "# 2026.12.16\n## **Scrum**\n- 飞书远端旧内容\n"
            ),
        )
        h.feishu.embedded_tables["ScrumWikiAuto1"] = [
            {
                "app_token": "app_w",
                "table_id": "tbl_w",
                "view_id": "vew_1",
                "title": "widget Open PR Review",
                "section_heading": "widget",
                "fields": [
                    {"field_name": "PR Index", "type": 15},
                    {"field_name": "PR负责人", "type": 1},
                    {
                        "field_name": "Status",
                        "type": 3,
                        "property": {
                            "options": [
                                {"name": "Pending"},
                                {"name": "Reviewing"},
                                {"name": "Merge Today"},
                            ]
                        },
                    },
                ],
                "records": [
                    {
                        "record_id": "rec1",
                        "fields": {"PR Index": "#101", "Status": "Pending"},
                    },
                    {
                        "record_id": "rec2",
                        "fields": {
                            "PR Index": "#102",
                            "PR负责人": "Bob",
                            "Status": "Reviewing",
                        },
                    },
                    {
                        "record_id": "rec3",
                        "fields": {"PR Index": "#103", "Status": "Pending"},
                    },
                ],
            }
        ]

        # Expire SYNC_INTERVAL so MainlineScan runs Feishu check
        old_ts = (h.clock.now() - SYNC_INTERVAL - timedelta(minutes=1)).isoformat()
        await h.service.store.set_state(LAST_SYNC_STATE.format(repo=REPO), old_ts)
        mainline_calls_before = sum(
            1 for t in h.runner.tasks if t.kind == TaskKind.MAINLINE_PLAN
        )

        await h.emit(
            Event(
                kind=EventKind.SCHEDULE_TICK,
                payload={"name": "review_scan"},
                source="schedule",
            )
        )

        # ZERO LLM calls for mainline_plan and ZERO mainline_sync jobs spawned since plan doc is unchanged!
        assert (
            sum(1 for t in h.runner.tasks if t.kind == TaskKind.MAINLINE_PLAN)
            == mainline_calls_before
        )
        assert not await h.service.store.list_jobs(
            repo=REPO, playbooks=["mainline_sync"]
        )

        raw_after = await h.service.store.get_state(scrum_board_key(REPO))
        board = ScrumBoardState.model_validate(raw_after)
        assert board.last_imported_revision == "20"
        # Unpushed local edit on 12-16 kept last_synced_revision at 10 for conflict safety
        assert board.last_synced_revision == "10"
        assert board.release.theme == "v0.5 新主题"
        # New day 12-21 auto-imported!
        assert "2026-12-21" in board.days
        assert any("1221" in e.text for e in board.days["2026-12-21"].entries)
        # Auto-synced day 12-18 picked up the mid-meeting addition!
        assert any("下午补充进展" in e.text for e in board.days["2026-12-18"].entries)
        # Locally edited unpushed day 12-16 was NOT overwritten!
        assert [e.text for e in board.days["2026-12-16"].entries] == [
            "Maria 本地未推送修改"
        ]
        # Dirty PR #101 preserved local status; clean #102 updated; new #103 added!
        prs = {tp.number: tp for tp in board.tracked_prs}
        assert prs[101].doc_status == "Merge Today" and prs[101].dirty is True
        assert prs[101].record_id == "rec1"
        assert prs[102].doc_status == "Reviewing" and prs[102].dirty is False
        assert prs[103].doc_status == "Pending"
        # Bitable owner column synced deterministically into pr_assignees (0 LLM tokens!)
        assignees = await h.service.store.list_assignees(REPO, 102)
        assert any(a.login == "bob" and a.role == "owner" for a in assignees)

        # Next tick 35m later: only Bitable changed (outer wiki revision still "20")
        h.feishu.embedded_tables["ScrumWikiAuto1"][0]["records"][2]["fields"][
            "Status"
        ] = "Merge Today"
        h.clock.advance(minutes=35)
        await h.emit(
            Event(
                kind=EventKind.SCHEDULE_TICK,
                payload={"name": "review_scan"},
                source="schedule",
            )
        )
        assert (
            sum(1 for t in h.runner.tasks if t.kind == TaskKind.MAINLINE_PLAN)
            == mainline_calls_before
        )
        board2 = ScrumBoardState.model_validate(
            await h.service.store.get_state(scrum_board_key(REPO))
        )
        assert {tp.number: tp for tp in board2.tracked_prs}[
            103
        ].doc_status == "Merge Today"

        # Now modify the Planning doc -> MainlineScan triggers mainline_sync!
        h.feishu.docs["PlanDocAuto1"] = FeishuFetchedDoc(
            source_id="plan_v05",
            title="v0.5 Planning",
            kind="docx",
            revision="2",
            markdown="# v0.5\n- Core stability\n- Brand new robotics track",
        )
        h.clock.advance(minutes=35)
        await h.emit(
            Event(
                kind=EventKind.SCHEDULE_TICK,
                payload={"name": "review_scan"},
                source="schedule",
            )
        )
        sync_jobs = await h.service.store.list_jobs(
            repo=REPO, playbooks=["mainline_sync"]
        )
        assert len(sync_jobs) == 1
    finally:
        await h.close()


async def test_scrum_page_catches_up_stale_board_from_cached_doc(
    tmp_path: Path,
) -> None:
    """Opening the Scrum page immediately catches up a stale scrum_board when
    feishu_doc cache already holds a newer revision (zero network/LLM calls)."""
    from auto_maintainer.domain.scrum import (
        ScrumBoardState,
        ScrumDay,
        ScrumEntry,
        scrum_board_key,
    )

    h = await Harness.create(tmp_path)
    try:
        h.forge.set_permission(REPO, "maria", Permission.ADMIN)
        h.service.settings.code_repo = REPO
        h.service.settings.owner = "maria"
        scrum_url = "https://infinigence.feishu.cn/wiki/ScrumCacheCatchup"
        roadmap = MainlineRoadmap(
            sources=[
                FeishuSourceConfig(
                    id="rlinf_scrum",
                    title="RLinf研发Scrum",
                    url=scrum_url,
                    kind="wiki",
                    role="scrum",
                    signals=["scrum"],
                )
            ]
        )
        h.memory.files[mainlines_path(REPO)] = dump_mainlines_yaml(roadmap)

        stale_board = ScrumBoardState(
            repo=REPO,
            scrum_source_id="rlinf_scrum",
            last_imported_revision="71254",
            last_synced_revision="71254",
            days={
                "2026-12-18": ScrumDay(
                    date="2026-12-18",
                    entries=[ScrumEntry(id="old", text="1218 内容")],
                    updated_by="feishu-sync",
                )
            },
        )
        await h.service.store.set_state(
            scrum_board_key(REPO), stale_board.model_dump(mode="json")
        )
        cached_doc = FeishuFetchedDoc(
            source_id="rlinf_scrum",
            title="RLinf研发Scrum",
            kind="wiki",
            revision="72083",
            markdown="# 2026.12.21\n## **Scrum**\n- 1221 最新进展\n",
        )
        await h.service.store.set_state(
            DOC_CACHE_STATE.format(repo=REPO, source_id="rlinf_scrum"),
            cached_doc.model_dump(mode="json"),
        )

        async with _client(h, tmp_path, "maria") as c:
            res = await c.get(f"/api/repos/{REPO}/scrum")
            assert res.status_code == 200
            data = res.json()
            assert "2026-12-21" in data["available_dates"]
            assert data["last_imported_revision"] == "72083"
    finally:
        await h.close()
