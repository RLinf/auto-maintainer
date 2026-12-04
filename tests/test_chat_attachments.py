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

"""Chat file uploads, agent read-only access, isolation, redaction, and cleanup."""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from auto_maintainer.agents.approver import auto_answer
from auto_maintainer.agents.container import ContainerSandbox
from auto_maintainer.domain.agents import (
    AgentQuestion,
    AgentTask,
    QuestionKind,
    TaskKind,
)
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.testing.demo import build_demo
from auto_maintainer.web import chat as chat_mod
from auto_maintainer.web.app import create_app


@pytest.fixture
async def demo(tmp_path: Path):
    h = await build_demo(tmp_path)
    h.forge.set_permission("acme/widget", "walt", Permission.WRITE)
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    yield h, app
    await h.close()


@contextlib.asynccontextmanager
async def _client(app, login: str | None) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        if login:
            await client.get(f"/auth/dev?login={login}")
            client.headers["x-am-csrf"] = client.cookies.get("am_csrf") or ""
        yield client


async def test_upload_attach_and_agent_access(demo) -> None:
    h, app = demo
    seen: list[AgentTask] = []

    def answer(task: AgentTask) -> dict:
        seen.append(task)
        return {"reply": "Read both files.", "proposals": []}

    h.runner.on("chat", answer)
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00"
    log_bytes = b"Traceback: ValueError on line 42\n"

    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "debug"})).json()
        base = f"/api/chat/threads/{thread['id']}"

        up_log = await maria.post(
            f"{base}/attachments",
            params={"filename": "报错日志.txt"},
            content=log_bytes,
            headers={"content-type": "text/plain"},
        )
        assert up_log.status_code == 200
        log_att = up_log.json()
        assert log_att["name"] == "报错日志.txt"
        assert log_att["content_type"] == "text/plain"
        assert log_att["size"] == len(log_bytes)

        up_png = await maria.post(
            f"{base}/attachments",
            params={"filename": "shot.png"},
            content=png_bytes,
            headers={"content-type": "image/png"},
        )
        assert up_png.status_code == 200
        png_att = up_png.json()
        assert png_att["name"] == "shot.png"
        assert png_att["content_type"] == "image/png"
        assert png_att["size"] == len(png_bytes)

        sent = await maria.post(
            f"{base}/messages",
            json={
                "text": "Check these files",
                "attachments": [log_att["id"], png_att["id"]],
            },
        )
        assert sent.status_code == 200
        payload = sent.json()
        assert [a["id"] for a in payload["message"]["attachments"]] == [
            log_att["id"],
            png_att["id"],
        ]
        await app.state.live_turns.wait(payload["run"], timeout=5)

        # Agent received the thread's attachment directory read-only and file paths in prompt.
        assert len(seen) == 1
        task = seen[0]
        att_dir = h.service.settings.scratch_dir / "chat-attachments" / thread["id"]
        assert att_dir in task.reference_dirs
        log_path = att_dir / log_att["id"] / "报错日志.txt"
        png_path = att_dir / png_att["id"] / "shot.png"
        assert log_path.read_bytes() == log_bytes
        assert png_path.read_bytes() == png_bytes
        assert str(log_path) in task.prompt
        assert str(png_path) in task.prompt
        assert "mounted read-only" in task.prompt

        # Owner can fetch inline raster image and force attachment download.
        img_inline = await maria.get(f"{base}/attachments/{png_att['id']}")
        assert img_inline.status_code == 200
        assert img_inline.content == png_bytes
        assert img_inline.headers["content-disposition"].startswith("inline;")
        assert img_inline.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in img_inline.headers["content-security-policy"]

        img_dl = await maria.get(f"{base}/attachments/{png_att['id']}?download=1")
        assert img_dl.status_code == 200
        assert img_dl.headers["content-disposition"].startswith("attachment;")

        # Non-image (including HTML/SVG) always forces Content-Disposition: attachment.
        log_dl = await maria.get(f"{base}/attachments/{log_att['id']}")
        assert log_dl.status_code == 200
        assert log_dl.content == log_bytes
        assert log_dl.headers["content-disposition"].startswith("attachment;")
        assert "filename*=UTF-8''" in log_dl.headers["content-disposition"]

        up_svg = await maria.post(
            f"{base}/attachments",
            params={"filename": "diagram.svg"},
            content=b"<svg><script>alert(1)</script></svg>",
            headers={"content-type": "image/svg+xml"},
        )
        svg_dl = await maria.get(f"{base}/attachments/{up_svg.json()['id']}")
        assert svg_dl.status_code == 200
        assert svg_dl.headers["content-disposition"].startswith("attachment;")
        assert svg_dl.headers["x-content-type-options"] == "nosniff"


async def test_attachment_only_message_and_empty_rejected(demo) -> None:
    h, app = demo
    seen: list[AgentTask] = []
    h.runner.on(
        "chat",
        lambda task: seen.append(task) or {"reply": "Got the file.", "proposals": []},
    )
    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": ""})).json()
        base = f"/api/chat/threads/{thread['id']}"
        empty = await maria.post(f"{base}/messages", json={"text": "   "})
        assert empty.status_code == 400

        up = (
            await maria.post(
                f"{base}/attachments",
                params={"filename": "notes.md"},
                content=b"# Notes\n",
                headers={"content-type": "text/markdown"},
            )
        ).json()
        sent = await maria.post(
            f"{base}/messages", json={"text": "", "attachments": [up["id"]]}
        )
        assert sent.status_code == 200
        await app.state.live_turns.wait(sent.json()["run"], timeout=5)
        assert len(seen) == 1
        assert "notes.md" in seen[0].prompt


async def test_attachment_isolation_and_permissions(demo) -> None:
    h, app = demo
    async with (
        _client(app, "maria") as maria,
        _client(app, "walt") as walt,
        _client(app, "stranger") as stranger,
    ):
        m_thread = (
            await maria.post("/api/chat/threads", json={"text": "private"})
        ).json()
        m_base = f"/api/chat/threads/{m_thread['id']}"
        att = (
            await maria.post(
                f"{m_base}/attachments",
                params={"filename": "secret.txt"},
                content=b"maria only",
            )
        ).json()

        # Another user cannot upload to or download from Maria's thread.
        assert (
            await walt.post(
                f"{m_base}/attachments", params={"filename": "x.txt"}, content=b"x"
            )
        ).status_code == 404
        assert (await walt.get(f"{m_base}/attachments/{att['id']}")).status_code == 404

        # Another user cannot attach Maria's attachment ID to their own thread.
        w_thread = (await walt.post("/api/chat/threads", json={"text": "mine"})).json()
        cross = await walt.post(
            f"/api/chat/threads/{w_thread['id']}/messages",
            json={"text": "steal", "attachments": [att["id"]]},
        )
        assert cross.status_code == 400

        # Path traversal IDs are refused.
        bad_id = await maria.post(
            f"{m_base}/messages",
            json={"text": "bad", "attachments": ["../other"]},
        )
        assert bad_id.status_code == 400

        # Someone without Grant.DISCUSS cannot upload.
        s_thread = (
            await stranger.post("/api/chat/threads", json={"text": "hi"})
        ).json()
        refused = await stranger.post(
            f"/api/chat/threads/{s_thread['id']}/attachments",
            params={"filename": "a.txt"},
            content=b"hi",
        )
        assert refused.status_code == 403


async def test_filename_sanitization_and_secret_redaction(demo) -> None:
    h, app = demo
    h.runner.on("chat", lambda task: {"reply": "Done.", "proposals": []})
    fake_token = "ghp_" + "a" * 30
    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "check"})).json()
        base = f"/api/chat/threads/{thread['id']}"

        up = await maria.post(
            f"{base}/attachments",
            params={"filename": "../../.env/config.txt"},
            content=f"TOKEN={fake_token}\n".encode(),
            headers={"content-type": "text/plain"},
        )
        assert up.status_code == 200
        att = up.json()
        assert att["name"] == "config.txt"
        assert att["redacted"] is True

        att_dir = h.service.settings.scratch_dir / "chat-attachments" / thread["id"]
        saved = att_dir / att["id"] / "config.txt"
        assert saved.is_file()
        assert fake_token not in saved.read_text(encoding="utf-8")
        assert "[removed GitHub token]" in saved.read_text(encoding="utf-8")

        sent = (
            await maria.post(
                f"{base}/messages",
                json={"text": "see file", "attachments": [att["id"]]},
            )
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        msgs = (await maria.get(f"{base}/messages")).json()
        assert "credential" in msgs[-1]["text"]


async def test_size_and_count_limits(demo, monkeypatch) -> None:
    h, app = demo
    monkeypatch.setattr(chat_mod, "MAX_ATTACHMENT_BYTES", 64)
    monkeypatch.setattr(chat_mod, "MAX_ATTACHMENTS_PER_MESSAGE", 2)
    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "lim"})).json()
        base = f"/api/chat/threads/{thread['id']}"

        too_big = await maria.post(
            f"{base}/attachments",
            params={"filename": "big.bin"},
            content=b"x" * 65,
        )
        assert too_big.status_code == 413

        ids = []
        for i in range(3):
            r = await maria.post(
                f"{base}/attachments",
                params={"filename": f"f{i}.txt"},
                content=b"ok",
            )
            assert r.status_code == 200
            ids.append(r.json()["id"])

        too_many = await maria.post(
            f"{base}/messages",
            json={"text": "many", "attachments": ids},
        )
        assert too_many.status_code == 400


def test_approver_and_container_mount_attachments_readonly(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    att_dir = tmp_path / "scratch" / "chat-attachments" / "chat_123"
    att_file = att_dir / "att_1" / "trace.log"
    att_file.parent.mkdir(parents=True)
    att_file.write_text("error\n", encoding="utf-8")

    task = AgentTask(
        kind=TaskKind.CHAT,
        prompt="read",
        workdir=workdir,
        reference_dirs=[att_dir],
    )
    read_q = AgentQuestion(
        kind=QuestionKind.PERMISSION,
        title="Read attachment",
        tool="read",
        paths=[str(att_file)],
    )
    edit_q = AgentQuestion(
        kind=QuestionKind.PERMISSION,
        title="Edit attachment",
        tool="edit",
        paths=[str(att_file)],
    )
    assert auto_answer(task, read_q).allow is True  # type: ignore[union-attr]
    assert auto_answer(task, edit_q).allow is False  # type: ignore[union-attr]

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    box = ContainerSandbox("auto-maintainer-agent:test")
    prepared = box.prepare(
        "run_test",
        workdir,
        run_dir,
        "/bin/echo",
        ["/bin/echo", "ok"],
        {},
        ro=task.reference_dirs,
    )
    expected = f"type=bind,src={att_dir},dst={att_dir},readonly"
    assert expected in prepared.argv


async def test_clean_disk_prunes_idle_attachments(demo) -> None:
    h, app = demo
    async with _client(app, "maria") as maria:
        old_th = (await maria.post("/api/chat/threads", json={"text": "old"})).json()
        live_th = (await maria.post("/api/chat/threads", json={"text": "live"})).json()
        fresh_th = (
            await maria.post("/api/chat/threads", json={"text": "fresh"})
        ).json()
        for th in (old_th, live_th, fresh_th):
            r = await maria.post(
                f"/api/chat/threads/{th['id']}/attachments",
                params={"filename": "a.txt"},
                content=b"data",
            )
            assert r.status_code == 200

    # Mark live_th as currently answering, and age old_th and live_th past cutoff.
    live_record = await h.service.store.get_thread(live_th["id"])
    assert live_record is not None
    live_record.live_run = "run_active"
    await h.service.store.save_thread(live_record)

    old_ts = (h.clock.now() - timedelta(days=10)).timestamp()
    for tid in (old_th["id"], live_th["id"]):
        for root_name in ("chat-attachments", "chat-attachments-meta"):
            folder = h.service.settings.scratch_dir / root_name / tid
            for dirpath, dirnames, filenames in os.walk(folder, topdown=False):
                for name in [*filenames, *dirnames]:
                    os.utime(os.path.join(dirpath, name), (old_ts, old_ts))
            os.utime(folder, (old_ts, old_ts))

    await h.service.clean_disk()

    scratch = h.service.settings.scratch_dir
    assert not (scratch / "chat-attachments" / old_th["id"]).exists()
    assert not (scratch / "chat-attachments-meta" / old_th["id"]).exists()
    assert (scratch / "chat-attachments" / live_th["id"]).is_dir()
    assert (scratch / "chat-attachments" / fresh_th["id"]).is_dir()


def test_ui_attachment_i18n_keys() -> None:
    root = Path(__file__).resolve().parents[1] / "ui" / "src"
    i18n_src = (root / "i18n.tsx").read_text(encoding="utf-8")
    for key in (
        "Attach files",
        "Remove file",
        "A message can attach at most 10 files.",
        "Each file must be 10 MB or smaller.",
        "Uploading…",
    ):
        assert re.search(rf'"{re.escape(key)}"\s*:', i18n_src), (
            f"missing zh translation for {key!r}"
        )
