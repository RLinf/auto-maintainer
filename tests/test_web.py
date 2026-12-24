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

"""The dashboard API: sign-in, view permissions, the configuration gate, proposals, overrides."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from auto_maintainer.domain.memory import lock_path
from auto_maintainer.domain.permissions import Permission
from auto_maintainer.profiles.layers import dump_yaml
from auto_maintainer.profiles.loader import IN_REPO_PATH
from auto_maintainer.testing.demo import build_demo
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


async def test_sign_in_and_view_permissions(demo) -> None:
    h, app = demo
    async with _client(app, None) as anon:
        assert (await anon.get("/api/prs")).status_code == 401
    async with _client(app, "stranger") as stranger:
        assert (await stranger.get("/api/prs")).json() == []
        assert (await stranger.get("/api/prs/acme/widget/42")).status_code == 403
    async with _client(app, "walt") as walt:
        rows = (await walt.get("/api/prs")).json()
        assert {r["number"] for r in rows} == {42, 43, 44}
        assert (
            await walt.post("/api/pause", json={}, headers={"x-am-csrf": "wrong"})
        ).status_code == 403


async def test_a_browser_that_lost_its_csrf_token_gets_a_new_one(demo) -> None:
    h, app = demo
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as phone:
        signed_in = await phone.get("/auth/dev?login=maria", follow_redirects=False)
        [csrf] = [
            c
            for c in signed_in.headers.get_list("set-cookie")
            if c.startswith("am_csrf=")
        ]
        assert "max-age=" in csrf.lower(), "it lasts as long as the session"
        # A phone that closed its browser keeps the session and may drop the token.
        phone.cookies.delete("am_csrf")
        refused = await phone.post(
            "/api/prs/refresh", json={}, headers={"x-am-csrf": ""}
        )
        assert refused.status_code == 403
        assert (await phone.get("/api/me")).status_code == 200
        token = phone.cookies.get("am_csrf")
        assert token, "the next read gives a new one"
        again = await phone.post(
            "/api/prs/refresh", json={}, headers={"x-am-csrf": token}
        )
        assert again.status_code == 200, again.text
        kept = await phone.get("/api/me")
        assert not [
            c for c in kept.headers.get_list("set-cookie") if c.startswith("am_csrf=")
        ], "a browser that has one keeps it"


async def test_active_session_slides_expiry_and_expires_after_idle(demo) -> None:
    import time

    from auto_maintainer.web import auth

    h, app = demo
    sessions: auth.Sessions = app.state.sessions
    now = time.time()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test.example"
    ) as client:
        # 1. Fresh session (< SESSION_REFRESH_AFTER old) does not spam Set-Cookie.
        await client.get("/auth/dev?login=maria", follow_redirects=False)
        csrf_token = client.cookies.get(auth.CSRF_COOKIE)
        assert csrf_token
        fresh = await client.get("/api/me")
        assert fresh.status_code == 200
        assert not [
            c
            for c in fresh.headers.get_list("set-cookie")
            if c.startswith(f"{auth.SESSION_COOKIE}=")
        ]

        # 2. Session idle for 5 days (2 days left) slides forward to ~7 days on use,
        #    while keeping the exact same CSRF token so concurrent tabs stay valid.
        aged = sessions.session_for(
            auth.User(login="maria", name="Maria", avatar_url="https://example/a.png"),
            now=now - 5 * 86400,
        )
        client.cookies.set(auth.SESSION_COOKIE, aged, domain="test.example")
        refreshed = await client.get("/api/me")
        assert refreshed.status_code == 200
        set_cookies = refreshed.headers.get_list("set-cookie")
        session_headers = [
            c for c in set_cookies if c.startswith(f"{auth.SESSION_COOKIE}=")
        ]
        csrf_headers = [c for c in set_cookies if c.startswith(f"{auth.CSRF_COOKIE}=")]
        assert len(session_headers) == 1
        assert len(csrf_headers) == 1
        assert f"max-age={auth.SESSION_TTL_SECONDS}" in session_headers[0].lower()
        assert f"{auth.CSRF_COOKIE}={csrf_token};" in csrf_headers[0]
        assert f"max-age={auth.SESSION_TTL_SECONDS}" in csrf_headers[0].lower()

        raw_cookie = (client.cookies.get(auth.SESSION_COOKIE) or "").strip('"')
        verified = sessions.verify(raw_cookie)
        assert verified is not None
        assert verified["login"] == "maria"
        assert verified["name"] == "Maria"
        assert verified["avatar_url"] == "https://example/a.png"
        assert verified["exp"] >= int(now) + auth.SESSION_TTL_SECONDS - 5

        # Next request is fresh again, and the preserved CSRF token still works.
        follow = await client.post(
            "/api/prs/refresh", json={}, headers={"x-am-csrf": csrf_token}
        )
        assert follow.status_code == 200
        assert not [
            c
            for c in follow.headers.get_list("set-cookie")
            if c.startswith(f"{auth.SESSION_COOKIE}=")
        ]

        # 3. A state-changing request with an aged session also slides it forward.
        client.cookies.set(auth.SESSION_COOKIE, aged, domain="test.example")
        post_refresh = await client.post(
            "/api/prs/refresh", json={}, headers={"x-am-csrf": csrf_token}
        )
        assert post_refresh.status_code == 200
        assert [
            c
            for c in post_refresh.headers.get_list("set-cookie")
            if c.startswith(f"{auth.SESSION_COOKIE}=")
        ]
        assert client.cookies.get(auth.CSRF_COOKIE) == csrf_token

        # 4. Logout with an aged session deletes cookies and is NOT re-issued.
        client.cookies.set(auth.SESSION_COOKIE, aged, domain="test.example")
        out = await client.post("/auth/logout")
        assert out.status_code == 200
        logout_session = [
            c
            for c in out.headers.get_list("set-cookie")
            if c.startswith(f"{auth.SESSION_COOKIE}=")
        ]
        assert len(logout_session) == 1
        assert "max-age=0" in logout_session[0].lower()

        # 5. Session inactive for > 7 days expires and requires signing in again.
        expired = sessions.session_for(
            auth.User(login="maria", name="Maria"),
            now=now - auth.SESSION_TTL_SECONDS - 60,
        )
        client.cookies.set(auth.SESSION_COOKIE, expired, domain="test.example")
        denied = await client.get("/api/me")
        assert denied.status_code == 401
        assert not [
            c
            for c in denied.headers.get_list("set-cookie")
            if c.startswith(f"{auth.SESSION_COOKIE}=")
        ]


async def test_settings_change_needs_a_maintainer(demo) -> None:
    h, app = demo
    yaml_text = "schema: 1\nextends: [dco]\nmerge: {enabled: false}\n"
    async with _client(app, "walt") as walt:
        profile = (await walt.get("/api/repos/acme/widget/profile")).json()
        assert (
            profile["can_configure"] is False
            and "needs admin" in profile["gate"]["reason"]
        )
        out = (
            await walt.put("/api/repos/acme/widget/settings", json={"yaml": yaml_text})
        ).json()
        assert out["approved"] is False and out["change"]["state"] == "open"
        change_id = out["change"]["id"]
        assert (
            await walt.post(f"/api/memory/changes/{change_id}/approve")
        ).status_code == 403
    assert (await h.service.profiles.active("acme/widget")).merge.enabled is True
    async with _client(app, "maria") as maria:
        out = (await maria.post(f"/api/memory/changes/{change_id}/approve")).json()
        assert out["state"] == "merged"
    assert (await h.service.profiles.active("acme/widget")).merge.enabled is False


async def test_review_guides_are_the_maintainers_setting(demo) -> None:
    h, app = demo
    url = "/api/repos/acme/widget/review-guides"
    async with _client(app, "walt") as walt:
        view = (await walt.get(url)).json()
        assert view["writing_guide"] is None and view["can_configure"] is False
        out = (await walt.put(url, json={"writing_guide": "Short."})).json()
        assert out["applied"] is False, "a non-maintainer proposes"
    profile = await h.service.profiles.active("acme/widget")
    assert profile is not None and profile.review.writing_guide is None
    async with _client(app, "maria") as maria:
        out = (
            await maria.put(
                url,
                json={"writing_guide": "Short and plain.", "quality_guide": "Taste."},
            )
        ).json()
        assert out["applied"] is True
        view = (await maria.get(url)).json()
        assert (view["writing_guide"], view["quality_guide"]) == (
            "Short and plain.\n",
            "Taste.\n",
        )
        out = await maria.put(
            url,
            json={
                "writing_guide": view["default_writing_guide"],
                "quality_guide": "Taste.",
            },
        )
        view = (await maria.get(url)).json()
        assert view["writing_guide"] is None, "the default text restores the default"


async def test_profile_approval_reports_a_failed_memory_write(demo) -> None:
    h, app = demo
    h.forge.put_file(
        "acme/widget", IN_REPO_PATH, dump_yaml({"schema": 1, "scope": {"min_pr": 9}})
    )
    state = await h.service.profiles.refresh("acme/widget")
    assert state.candidate_hash
    stage = h.memory.stage_change
    calls = 0

    async def push_rejected_once(change):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("git exited with 1: failed to push some refs")
        return await stage(change)

    h.memory.stage_change = push_rejected_once
    url = "/api/repos/acme/widget/profile/approve"
    async with _client(app, "maria") as maria:
        failed = await maria.post(url, json={"hash": state.candidate_hash})
        assert failed.status_code == 502
        assert "failed to push" in failed.json()["detail"]
        assert (await h.service.profiles.active("acme/widget")).scope.min_pr != 9

        retried = await maria.post(url, json={"hash": state.candidate_hash})
        assert retried.status_code == 200, retried.text
        assert retried.json()["change"]["state"] == "merged"
    locks = [
        c
        for c in await h.store.list_memory_changes(None)
        if c.repos == ["acme/widget"] and lock_path("acme/widget") in c.files
    ]
    assert len(locks) == 1, "the retry approves the change it already staged"
    assert (await h.service.profiles.active("acme/widget")).scope.min_pr == 9


async def test_a_settings_change_lists_its_profile_before_and_after(demo) -> None:
    h, app = demo
    yaml_text = "schema: 1\nextends: [dco]\nmerge: {enabled: false}\n"
    async with _client(app, "walt") as walt:
        out = (
            await walt.put("/api/repos/acme/widget/settings", json={"yaml": yaml_text})
        ).json()
        assert out["before"]["merge"]["enabled"] is True
        assert out["after"]["merge"]["enabled"] is False
        listed = (await walt.get("/api/memory/changes")).json()
    change = next(c for c in listed if c["id"] == out["change"]["id"])
    [profile] = change["profiles"]
    assert profile["repo"] == "acme/widget"
    assert profile["before"]["merge"]["enabled"] is True
    assert profile["after"]["merge"]["enabled"] is False


async def test_memory_changes_include_file_diffs_against_current_memory(demo) -> None:
    from auto_maintainer.domain.memory import MemoryChange, Tier, repo_dir

    h, app = demo
    lessons_path = f"{repo_dir('acme/widget')}/knowledge/review_lessons.md"
    new_path = f"{repo_dir('acme/widget')}/knowledge/extra.md"
    gone_path = f"{repo_dir('acme/widget')}/knowledge/old.md"
    h.memory.files[lessons_path] = "# Review lessons\n- Keep PRs focused.\n"
    h.memory.files[gone_path] = "obsolete\n"
    change = MemoryChange(
        tier=Tier.T1,
        title="update lessons",
        files={
            lessons_path: "# Review lessons\n- Keep PRs focused.\n- Skip style nits.\n",
            new_path: "fresh file\n",
            gone_path: None,
        },
        repos=["acme/widget"],
    )
    await h.store.save_memory_change(change)
    async with _client(app, "walt") as walt:
        listed = (await walt.get("/api/memory/changes")).json()
        single = (await walt.get(f"/api/memory/changes/{change.id}")).json()
    found = next(c for c in listed if c["id"] == change.id)
    for item in (found, single):
        diffs = item["diffs"]
        assert "+- Skip style nits." in diffs[lessons_path]
        assert f"--- a/{lessons_path}" in diffs[lessons_path]
        assert "--- /dev/null" in diffs[new_path]
        assert "+fresh file" in diffs[new_path]
        assert "+++ /dev/null" in diffs[gone_path]
        assert "-obsolete" in diffs[gone_path]


async def test_saving_settings_reports_a_failed_memory_write(demo) -> None:
    h, app = demo

    async def push_rejected(change):
        raise RuntimeError("git exited with 1: failed to push some refs")

    h.memory.stage_change = push_rejected
    async with _client(app, "maria") as maria:
        out = await maria.put(
            "/api/repos/acme/widget/settings",
            json={"yaml": "schema: 1\nmerge: {enabled: false}\n"},
        )
    assert out.status_code == 502 and "failed to push" in out.json()["detail"]
    assert (await h.service.profiles.active("acme/widget")).merge.enabled is True


async def test_a_lesson_from_chat_stays_on_the_answer(demo) -> None:
    from auto_maintainer.domain.agents import AgentEvent, AgentEventType

    h, app = demo
    h.runner.on(
        "chat",
        lambda task: {
            "reply": "Saved.",
            "proposals": [
                {"kind": "lesson", "repo": "acme/widget", "lesson": "Docs PRs are P3."}
            ],
        },
    )
    h.runner.steps["chat"] = [
        AgentEvent(type=AgentEventType.THINKING, text="Reading the "),
        AgentEvent(type=AgentEventType.THINKING, text="priority rules."),
        AgentEvent(type=AgentEventType.TOOL_CALL, text="Read file", data={"path": "x"}),
    ]
    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        base = f"/api/chat/threads/{thread['id']}"
        sent = (await maria.post(f"{base}/messages", json={"text": "Docs: P3"})).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        answer = (await maria.get(f"{base}/messages")).json()[-1]
        await h.service.actuator.drain()
        [change_id] = answer["changes"]
        change = (await maria.get(f"/api/memory/changes/{change_id}")).json()
        steps = (
            await maria.get(f"{base}/steps", params={"run": answer["run_id"]})
        ).json()
        live = (await maria.get(f"{base}/steps")).json()
        other = await maria.get(f"{base}/steps", params={"run": "run_elsewhere"})
    assert change["state"] == "merged" and change["description"] == "Docs PRs are P3."
    kinds = [s["kind"] for s in steps["steps"]]
    assert kinds == ["start", "thinking", "tool", "done"], kinds
    assert steps["steps"][1]["text"] == "Reading the priority rules."
    assert steps["live"] is False and live == {"run": None, "live": False, "steps": []}
    assert other.status_code == 404


async def test_a_priority_lesson_stays_out_of_reviews(demo) -> None:
    from auto_maintainer.domain.memory import repo_dir

    h, app = demo
    rule = "Keep P0 for blocking fixes and PRs that merge at once."
    h.runner.on(
        "chat",
        lambda task: {
            "reply": "Saved.",
            "proposals": [
                {
                    "kind": "lesson",
                    "repo": "acme/widget",
                    "lesson": rule,
                    "lesson_for": "priority",
                }
            ],
        },
    )
    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        sent = (
            await maria.post(
                f"/api/chat/threads/{thread['id']}/messages", json={"text": "P0: few"}
            )
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        await h.service.actuator.drain()
    profile = await h.service.profiles.active("acme/widget")
    assert profile is not None
    path = f"{repo_dir('acme/widget')}/knowledge/priority_lessons.md"
    assert rule in h.memory.files[path]
    assert rule in await h.service.knowledge.priority_lessons("acme/widget", profile)
    assert rule not in await h.service.knowledge.review_lessons("acme/widget", profile)


async def test_duplicate_lesson_from_chat_is_not_appended_twice(demo) -> None:
    from auto_maintainer.domain.memory import repo_dir

    h, app = demo
    path = f"{repo_dir('acme/widget')}/knowledge/review_lessons.md"
    h.memory.files[path] = "# Review lessons\n- Keep reviews concise.\n"
    h.runner.on(
        "chat",
        lambda task: {
            "reply": "Checked.",
            "proposals": [
                {
                    "kind": "lesson",
                    "repo": "acme/widget",
                    "lesson": "keep reviews concise",
                }
            ],
        },
    )
    async with _client(app, "maria") as maria:
        thread = (await maria.post("/api/chat/threads", json={"text": "hi"})).json()
        base = f"/api/chat/threads/{thread['id']}"
        sent = (
            await maria.post(f"{base}/messages", json={"text": "keep reviews concise"})
        ).json()
        await app.state.live_turns.wait(sent["run"], timeout=5)
        answer = (await maria.get(f"{base}/messages")).json()[-1]
        await h.service.actuator.drain()
    assert answer["changes"] == []
    assert "already covered" in answer["text"]
    assert h.memory.files[path].count("Keep reviews concise.") == 1


async def test_edits_to_a_review_draft_are_saved_without_posting(demo) -> None:
    h, app = demo
    async with _client(app, "maria") as maria:
        targets = [{"repo": "acme/widget", "number": 42}]
        await maria.post("/api/reviews", json={"prs": targets})
        await h.settle()
        review = next(
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["action"]["action"]["kind"] == "review.post"
            and p["action"]["action"]["number"] == 42
        )
        payload = dict(review["action"]["action"]["payload"])
        payload["body"] = payload["body"] + "\n\nThanks for the fix."
        saved = await maria.post(
            f"/api/proposals/{review['id']}/edit", json={"payload": payload}
        )
        assert saved.status_code == 200, saved.text
        bad = await maria.post(
            f"/api/proposals/{review['id']}/edit",
            json={"payload": {**payload, "body": None}},
        )
        after = next(
            p
            for p in (await maria.get("/api/proposals")).json()
            if p["id"] == review["id"]
        )
    assert bad.status_code == 409
    assert after["state"] == "pending" and after["edited"] is True
    assert after["action"]["action"]["payload"]["body"].endswith("Thanks for the fix.")
    assert h.forge.writes_of("create_review") == [], "saving posts nothing"


async def test_refreshing_a_pr_needs_an_active_repository(demo) -> None:
    h, app = demo
    record = await h.store.get_repo("acme/widget")
    assert record is not None
    record.active = False
    await h.store.save_repo(record)
    async with _client(app, "maria") as maria:
        out = await maria.post("/api/prs/acme/widget/42/refresh")
    assert out.status_code == 409 and "until its profile is approved" in out.text


async def test_approve_and_edit_a_proposal(demo) -> None:
    h, app = demo
    async with _client(app, "maria") as maria:
        targets = [{"repo": "acme/widget", "number": n} for n in (42, 43)]
        started = (await maria.post("/api/reviews", json={"prs": targets})).json()
        assert [r["run"] for r in started] == ["review", "review"]
        await h.settle()
        rows = {r["number"]: r for r in (await maria.get("/api/prs")).json()}
        assert rows[42]["review_activity"]["draft"]["for"] == "maria"
        assert (rows[42]["quality"]["score"], rows[42]["quality"]["band"]) == (
            88,
            "good",
        ), "the reviewing agent's judgment"
        assert rows[43]["quality"]["posted"] is False, "a draft, not posted yet"
        assert rows[44]["quality"] is None, "not reviewed"
        detail = (await maria.get("/api/prs/acme/widget/42")).json()
        assert detail["quality"] == rows[42]["quality"]
        again = await maria.post("/api/quality", json={"prs": targets[:1]})
        assert again.json()[0]["run"] == "score"
        await h.settle()
        rows = {r["number"]: r for r in (await maria.get("/api/prs")).json()}
        assert rows[42]["quality"]["rescored"] is True
        quick = await maria.post(
            "/api/quality", json={"prs": [{"repo": "acme/widget", "number": 44}]}
        )
        assert quick.status_code == 200
        await h.settle()
        rows = {r["number"]: r for r in (await maria.get("/api/prs")).json()}
        assert rows[44]["quality"] is None and rows[44]["quick_quality"]["score"] == 93
        assert rows[44]["quick_quality"]["reasons"]["zh"], "a reason per language"

        many = [{"repo": "acme/widget", "number": n} for n in (43, 44)]
        await maria.post("/api/quality", json={"prs": many})
        await h.settle()
        jobs = {
            j.number: j.playbook
            for j in await h.store.list_jobs(repo="acme/widget", limit=500)
            if j.playbook in ("quality", "quick_quality")
            and (j.events[0].get("payload") or {}).get("by") == "maria"
            and j.number in (43, 44)
        }
        assert jobs == {43: "quality", 44: "quick_quality"}, (
            "many at once: a reviewed PR from its review, the rest in the background"
        )
        proposals = (await maria.get("/api/proposals")).json()
        review = next(
            p
            for p in proposals
            if p["action"]["action"]["kind"] == "review.post"
            and p["action"]["action"]["number"] == 42
        )
        payload = dict(review["action"]["action"]["payload"])
        payload["body"] = payload["body"] + "\n\nThanks for the fix."
        out = await maria.post(
            f"/api/proposals/{review['id']}/approve", json={"payload": payload}
        )
        assert out.status_code == 200, out.text
        await h.settle()
        [posted] = h.forge.writes_of("create_review")
        assert posted["body"].rstrip().endswith("approved by maria.</sub>")
        assert "Thanks for the fix." in posted["body"]
        signals = await h.store.list_signals("acme/widget")
        assert any(s.kind == "draft_edited" for s in signals), "the edit is a signal"

        h.service.set_dev_mode(True)
        pending = (await maria.get("/api/proposals")).json()
        other = next(
            p for p in pending if p["action"]["action"]["kind"] == "review.post"
        )
        approve = await maria.post(f"/api/proposals/{other['id']}/approve", json={})
        assert approve.status_code == 200
        await h.settle()
        assert len(h.forge.writes_of("create_review")) == 1, "dev mode holds approvals"


async def test_override_requires_reason_and_starts_calibration(demo) -> None:
    h, app = demo
    async with _client(app, "walt") as walt:
        refused = await walt.post(
            "/api/prs/acme/widget/43/override", json={"tier": "P0", "reason": "x"}
        )
        assert refused.status_code == 403, "a reviewer's role does not override"
    h.memory.files["config/access.yaml"] = (
        "people: {walt: {grants: {priority.override: true}}}\n"
    )
    await h.service.reload_access()
    async with _client(app, "walt") as walt:
        assert (
            await walt.post(
                "/api/prs/acme/widget/43/override", json={"tier": "P0", "reason": " "}
            )
        ).status_code == 422
        out = (
            await walt.post(
                "/api/prs/acme/widget/43/override",
                json={"tier": "P0", "reason": "partner deadline this week"},
            )
        ).json()
        assert out["tier"] == "P0" and out["override_by"] == "walt"
        await h.settle()
    threads = await h.store.list_threads("walt")
    assert threads and "Calibration" in threads[0].title


async def test_an_unbuilt_dashboard_explains_itself(
    demo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import auto_maintainer.web.app as web_app
    from auto_maintainer.web.dashboard import ensure_built

    h, _ = demo
    monkeypatch.setattr(web_app, "STATIC", tmp_path / "no-static")
    app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
    async with _client(app, None) as anon:
        page = await anon.get("/")
        assert page.status_code == 503 and "The dashboard is not built" in page.text
        assert "npm ci" in page.text
        assert (await anon.get("/queue/anything")).status_code == 503
        assert (await anon.get("/api/no-such-endpoint")).status_code == 404
        assert (await anon.get("/healthz")).status_code == 200
    messages: list[str] = []
    assert not ensure_built(tmp_path / "no-ui", tmp_path / "no-static", messages.append)
    assert "no sources" in messages[0]


def test_the_dashboard_rebuilds_when_its_sources_change(tmp_path: Path) -> None:
    import os

    from auto_maintainer.web.dashboard import needs_build

    ui, static = tmp_path / "ui", tmp_path / "static"
    (ui / "src").mkdir(parents=True)
    (ui / "package.json").write_text("{}")
    (ui / "src" / "App.tsx").write_text("old")
    assert needs_build(ui, static)
    static.mkdir()
    (static / "index.html").write_text("<html>")
    assert not needs_build(ui, static)
    later = (static / "index.html").stat().st_mtime + 10
    os.utime(ui / "src" / "App.tsx", (later, later))
    assert needs_build(ui, static)


async def test_the_agent_knows_the_page_it_is_asked_from(demo) -> None:
    h, app = demo
    seen: list[str] = []

    def answer(task):
        seen.append(task.prompt)
        return {"reply": "It needs one more approval.", "proposals": []}

    h.runner.on("chat", answer)
    context = {"page": "pr", "repo": "acme/widget", "number": 42}
    async with _client(app, "walt") as walt:
        target = [{"repo": "acme/widget", "number": 42}]
        await walt.post("/api/reviews", json={"prs": target})
        await h.settle()
        thread = (
            await walt.post(
                "/api/chat/threads", json={"text": "status?", "context": context}
            )
        ).json()
        assert thread["repo"] == "acme/widget"
        reply = await walt.post(
            f"/api/chat/threads/{thread['id']}/messages",
            json={"text": "What blocks this PR?", "context": context},
        )
        assert reply.status_code == 200, reply.text
        await app.state.live_turns.wait(reply.json()["run"], timeout=5)
        hidden = await walt.post(
            "/api/chat/threads",
            json={"text": "x", "context": {"page": "repo", "repo": "other/secret"}},
        )
        assert hidden.status_code == 403
    assert "looking at acme/widget#42" in seen[0] and "'this PR'" in seen[0]
    assert "Internal quality" in seen[0] and "88/100" in seen[0]


async def test_the_queue_and_settings_go_only_into_prompts_that_need_them(
    demo,
) -> None:
    """About 18 KB a message: a question on a PR page gets neither, and is told where
    to read them; the Settings page, or a question about them, gets them."""
    h, app = demo
    seen: list[str] = []

    def answer(task):
        seen.append(task.prompt)
        return {"reply": "ok", "proposals": []}

    h.runner.on("chat", answer)
    on_pr = {"page": "pr", "repo": "acme/widget", "number": 42}
    async with _client(app, "maria") as maria:
        for text, context in (
            ("What blocks this PR?", on_pr),
            ("Why so slow?", {"page": "settings"}),
            ("Which PR should I review next?", on_pr),
        ):
            thread = (
                await maria.post(
                    "/api/chat/threads", json={"text": text, "context": context}
                )
            ).json()
            sent = await maria.post(
                f"/api/chat/threads/{thread['id']}/messages",
                json={"text": text, "context": context},
            )
            assert sent.status_code == 200, sent.text
            await app.state.live_turns.wait(sent.json()["run"], timeout=5)
    plain, settings, queue = seen
    assert "Review queue (internal)" not in plain and "Service settings" not in plain
    assert "`am-read /api/settings`" in plain and "`am-read /api/prs`" in plain
    assert "Service settings" in settings and "Review queue (internal)" not in settings
    assert "Review queue (internal)" in queue


async def test_the_agent_reads_the_dashboard_as_the_person_it_talks_with(demo) -> None:
    """A conversation's agent reads what the person may see on the dashboard, through
    the records door, beyond the page they have open: a PR's record with its review
    draft's comments; not another repository; the log only for operators and the
    owner. The token ends with the turn."""
    from datetime import timedelta

    from auto_maintainer.domain.actions import (
        ActionKind,
        ActionStatus,
        InlineComment,
        ReviewPostPayload,
        make_action,
    )
    from auto_maintainer.domain.records import ActionRecord

    h, app = demo
    action = make_action(
        ActionKind.REVIEW_POST,
        "acme/widget",
        ReviewPostPayload(
            body="Review.",
            comments=[
                InlineComment(path="src/a.py", line=12, start_line=9, body="x"),
                InlineComment(path="src/b.py", line=3, body="y"),
            ],
        ),
        number=42,
        head_sha="a" * 40,
    )
    await h.store.add_action(
        ActionRecord(
            action=action,
            status=ActionStatus.FAILED,
            error="leak guard: mentions the priority tier 'P2'",
            updated_at=action.created_at + timedelta(days=1),
        )
    )
    tasks: list = []

    def answer(task):
        tasks.append(task)
        return {"reply": "The leak guard refused it.", "proposals": []}

    h.runner.on("chat", answer)
    context = {"page": "pr", "repo": "acme/widget", "number": 42}
    async with _client(app, "walt") as walt:
        thread = (
            await walt.post("/api/chat/threads", json={"text": "x", "context": context})
        ).json()
        sent = await walt.post(
            f"/api/chat/threads/{thread['id']}/messages",
            json={"text": "Why did the review not post?", "context": context},
        )
        await app.state.live_turns.wait(sent.json()["run"], timeout=5)
        reply = (await walt.get(f"/api/chat/threads/{thread['id']}/messages")).json()[
            -1
        ]
    assert reply["text"] == "The leak guard refused it."
    task = tasks[-1]
    assert task.records_token and "am-read /api/<path>" in task.prompt
    assert task.env["AM_RECORDS_SOCKET"].endswith("records.sock")
    door = app.state.records
    assert (await door.read(task.records_token, "/api/prs"))[0] == 403, "turn over"
    token = await door.grant("walt")
    status, text = await door.read(token, "/api/prs/acme/widget/42/record")
    assert status == 200 and "review.post at aaaaaaa: failed" in text
    assert (
        "draft: COMMENT review, 2 inline comments at src/a.py:9-12, src/b.py:3" in text
    )
    assert "last changed" in text
    assert (await door.read(token, "/api/prs/other/secret/1/record"))[0] in (403, 404)
    assert (await door.read(token, "/api/service/log?text=act_"))[0] == 403
    assert (await door.read(token, "/api/events"))[0] == 400
    assert (await door.read(token, "http://elsewhere/api/prs"))[0] == 400
    assert (await door.read(token, "/auth/logout"))[0] == 400
    owner = await door.grant("maria")
    assert (await door.read(owner, "/api/service/log?text=act_"))[0] == 200
    await door.stop()


def test_a_log_lookup_returns_the_latest_lines_about_it(tmp_path: Path) -> None:
    from auto_maintainer.web.records import LOG_MATCHES, _log_lines

    log = tmp_path / "service.log"
    log.write_text(
        "".join(f"line {i} job_x\n" for i in range(LOG_MATCHES + 5)) + "other\n"
    )
    found = _log_lines(log, "JOB_X").splitlines()
    assert len(found) == LOG_MATCHES and found[-1] == f"line {LOG_MATCHES + 4} job_x"
    assert "no recent line" in _log_lines(log, "act_missing")
    assert "cannot be read" in _log_lines(tmp_path / "none.log", "x")


async def test_am_read_reads_through_the_door_socket(demo, monkeypatch, capsys) -> None:
    """The command an agent runs: a path of the dashboard's API, answered as the
    person over the door's socket; --index lists what it can read."""
    import asyncio
    import json

    from auto_maintainer.agents import records_cli

    _, app = demo
    door = app.state.records
    token = await door.grant("walt")
    monkeypatch.setenv("AM_RECORDS_TOKEN", token)
    monkeypatch.setenv("AM_RECORDS_SOCKET", str(door.socket_path))
    assert await asyncio.to_thread(records_cli.main, ["/api/prs"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["repo"] for r in rows} == {"acme/widget"}
    assert await asyncio.to_thread(records_cli.main, ["--index"]) == 0
    index = capsys.readouterr().out
    assert "/api/prs/{repo}/{number}/record" in index and "/api/events" not in index
    assert await asyncio.to_thread(records_cli.main, ["/etc/passwd"]) == 2
    door.revoke(token)
    assert await asyncio.to_thread(records_cli.main, ["/api/prs"]) == 1
    await door.stop()


def test_the_build_a_tab_compares_with_is_the_served_main_script(tmp_path) -> None:
    from auto_maintainer.web.dashboard import build_id

    assert build_id(tmp_path) is None
    (tmp_path / "index.html").write_text(
        '<script type="module" crossorigin src="/assets/index-5CeVfSDV.js"></script>'
    )
    assert build_id(tmp_path) == "index-5CeVfSDV.js"


async def test_the_served_build_is_public(tmp_path) -> None:
    """An open tab asks which build the server serves, signed in or not."""
    import httpx

    from auto_maintainer.testing.demo import build_demo
    from auto_maintainer.web.app import create_app

    h = await build_demo(tmp_path)
    try:
        app = create_app(h.service, data_dir=tmp_path, allow_dev_login=True)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            got = await client.get("/api/version")
        assert got.status_code == 200 and set(got.json()) == {"build"}
    finally:
        await h.close()


async def test_the_pr_page_gets_its_timeline_without_the_actions_payloads(
    demo,
) -> None:
    """A PR's actions carry review drafts and patches (one PR's ran to 1.4 MB): the
    page's timeline gets each without its payload, a review keeps how many findings
    it leaves to fix, and each posted review comes with its inline comments."""
    from auto_maintainer.domain.actions import (
        ActionKind,
        ReviewPostPayload,
        make_action,
    )
    from auto_maintainer.domain.records import ActionRecord, ReviewRecord

    h, app = demo
    action = make_action(
        ActionKind.REVIEW_POST,
        "acme/widget",
        ReviewPostPayload(
            body="x" * 50_000,
            event="COMMENT",
            comments=[{"path": "src/a.py", "line": 3, "body": "use a set"}],
            result={
                "findings": [{"title": "a"}, {"title": "b"}],
                "statuses": [{"status": "resolved"}, {"status": "open"}],
            },
        ),
        number=42,
        head_sha="a" * 40,
        discriminator="t",
    )
    await h.store.add_action(ActionRecord(action=action, status="executed"))
    await h.store.add_review_record(
        ReviewRecord(
            repo="acme/widget",
            number=42,
            sha="a" * 40,
            kind="review",
            action_id=action.id,
            result={},
        )
    )
    async with _client(app, "maria") as maria:
        detail = (await maria.get("/api/prs/acme/widget/42")).json()
    [row] = [a for a in detail["actions"] if a["action"]["id"] == action.id]
    assert row["action"]["payload"] == {"fixable": 3}
    assert row["status"] == "executed" and row["action"]["kind"] == "review.post"
    [review] = [r for r in detail["reviews"] if r["action_id"] == action.id]
    [comment] = review["comments"]
    assert (comment["path"], comment["line"], comment["body"]) == (
        "src/a.py",
        3,
        "use a set",
    )


async def test_thread_reply_proposals_include_target_thread_context(demo) -> None:
    from auto_maintainer.domain.actions import (
        ActionKind,
        Proposal,
        ThreadReplyPayload,
        make_action,
    )
    from auto_maintainer.domain.records import ActionRecord
    from auto_maintainer.domain.snapshot import ReviewThread, ThreadComment

    h, app = demo
    pr = await h.store.get_snapshot("acme/widget", 42)
    assert pr is not None
    pr_with_threads = pr.model_copy(
        update={
            "url": "https://github.com/acme/widget/pull/42",
            "threads": [
                ReviewThread(
                    id="thr_1",
                    path="src/runner.py",
                    line=42,
                    comments=[
                        ThreadComment(
                            id=4732244491,
                            author="auto-maintainer",
                            body="**F1 · major · correctness: Missing lock**\n\nGuard shared state.",
                        )
                    ],
                ),
                ReviewThread(
                    id="thr_5",
                    path="src/worker.py",
                    line=108,
                    comments=[
                        ThreadComment(
                            id=4732244498,
                            author="auto-maintainer",
                            body="<!-- am:review -->\n\n**F5 · minor · cleanup: Unused helper**",
                        )
                    ],
                ),
            ],
        }
    )
    await h.store.save_snapshot(pr_with_threads)

    # Legacy payloads (comment_id + body only) are enriched from the stored PR snapshot,
    # and a proposal whose thread is missing from the snapshot falls back to payload fields.
    cases = [
        (
            "F1",
            ThreadReplyPayload(comment_id=4732244491, body="Resolved in `83e14d8`."),
        ),
        (
            "F5",
            ThreadReplyPayload(comment_id=4732244498, body="Resolved in `83e14d8`."),
        ),
        (
            "F6",
            ThreadReplyPayload(
                comment_id=4732244500,
                body="Resolved in `83e14d8`.",
                path="src/config.py",
                line=19,
                author="maria",
                excerpt="Validate timeout",
            ),
        ),
    ]
    proposal_ids: dict[str, str] = {}
    for disc, payload in cases:
        action = make_action(
            ActionKind.THREAD_REPLY,
            "acme/widget",
            payload,
            number=42,
            head_sha="83e14d8" + "0" * 33,
            discriminator=disc,
            draft_for="maria",
        )
        prop = Proposal(action_id=action.id, repo=action.repo, requested_by="maria")
        await h.store.add_action(ActionRecord(action=action, status="proposed"))
        await h.store.add_proposal(prop)
        proposal_ids[disc] = prop.id

    async with _client(app, "maria") as maria:
        rows = {p["id"]: p for p in (await maria.get("/api/proposals")).json()}

        f1 = rows[proposal_ids["F1"]]["thread"]
        assert f1 == {
            "comment_id": 4732244491,
            "path": "src/runner.py",
            "line": 42,
            "author": "auto-maintainer",
            "excerpt": "**F1 · major · correctness: Missing lock**",
            "url": "https://github.com/acme/widget/pull/42#discussion_r4732244491",
        }
        f5 = rows[proposal_ids["F5"]]["thread"]
        assert f5 == {
            "comment_id": 4732244498,
            "path": "src/worker.py",
            "line": 108,
            "author": "auto-maintainer",
            "excerpt": "**F5 · minor · cleanup: Unused helper**",
            "url": "https://github.com/acme/widget/pull/42#discussion_r4732244498",
        }
        f6 = rows[proposal_ids["F6"]]["thread"]
        assert f6 == {
            "comment_id": 4732244500,
            "path": "src/config.py",
            "line": 19,
            "author": "maria",
            "excerpt": "Validate timeout",
            "url": "https://github.com/acme/widget/pull/42#discussion_r4732244500",
        }

        # Editing the reply body keeps the target comment_id and context intact.
        edited = await maria.post(
            f"/api/proposals/{proposal_ids['F6']}/edit",
            json={
                "payload": {
                    "comment_id": 1,
                    "body": "Fixed in `83e14d8`.",
                    "path": "wrong.py",
                }
            },
        )
        assert edited.status_code == 200, edited.text
        after = {p["id"]: p for p in (await maria.get("/api/proposals")).json()}[
            proposal_ids["F6"]
        ]
        assert after["action"]["action"]["payload"]["body"] == "Fixed in `83e14d8`."
        assert after["action"]["action"]["payload"]["comment_id"] == 4732244500
        assert after["action"]["action"]["payload"]["path"] == "src/config.py"


async def test_thread_reply_approve_as_me_and_as_service(demo) -> None:
    """A reviewer may approve ``thread.reply`` proposals either as themselves (``as_me: true``)
    or as the service account, and cannot spoof another person's ``post_as`` login."""
    from auto_maintainer.actuator.pipeline import ApprovalError
    from auto_maintainer.domain.actions import (
        ActionKind,
        Proposal,
        ThreadReplyPayload,
        make_action,
    )
    from auto_maintainer.domain.records import ActionRecord
    from auto_maintainer.store.secrets import UserToken

    h, app = demo
    assert h.service.a.user_tokens is not None
    await h.service.a.user_tokens.set("maria", UserToken(token="m-tok"))
    # Raise thread.reply to propose so approvals execute through the actuator.
    profile_path = "repos/acme/widget/profile.yaml"
    h.memory.files[profile_path] = (
        h.memory.files[profile_path]
        .replace(
            "  comment.upsert: {level: propose}\n",
            "  comment.upsert: {level: propose}\n  thread.reply: {level: propose}\n",
        )
        .replace(
            "  comment.upsert:\n    level: propose\n",
            "  comment.upsert:\n    level: propose\n  thread.reply:\n    level: propose\n",
        )
    )
    if "thread.reply" not in h.memory.files[profile_path]:
        import yaml

        data = yaml.safe_load(h.memory.files[profile_path])
        data.setdefault("actions", {})["thread.reply"] = {"level": "propose"}
        h.memory.files[profile_path] = yaml.safe_dump(data, sort_keys=False)
    await h.approve_directly("acme/widget", "maria")

    pr = await h.store.get_snapshot("acme/widget", 42)
    assert pr is not None

    def _add_reply(disc: str, comment_id: int) -> tuple[ActionRecord, Proposal]:
        action = make_action(
            ActionKind.THREAD_REPLY,
            "acme/widget",
            ThreadReplyPayload(comment_id=comment_id, body=f"Resolved {disc}."),
            number=42,
            head_sha=pr.head_sha,
            discriminator=disc,
            draft_for="maria",
        )
        rec = ActionRecord(action=action, status="proposed")
        prop = Proposal(action_id=action.id, repo=action.repo, requested_by="maria")
        return rec, prop

    r1, p1 = _add_reply("F1", 4732244491)
    r2, p2 = _add_reply("F2", 4732244492)
    r3, p3 = _add_reply("F3", 4732244493)
    for rec, prop in ((r1, p1), (r2, p2), (r3, p3)):
        await h.store.add_action(rec)
        await h.store.add_proposal(prop)

    # Spoofing another login for post_as is refused.
    with pytest.raises(ApprovalError):
        await h.service.pipeline.approve(p3.id, "maria", post_as="walt")

    async with _client(app, "maria") as maria:
        as_me = await maria.post(
            f"/api/proposals/{p1.id}/approve", json={"as_me": True}
        )
        assert as_me.status_code == 200, as_me.text
        as_svc = await maria.post(
            f"/api/proposals/{p2.id}/approve", json={"as_me": False}
        )
        assert as_svc.status_code == 200, as_svc.text

    await h.service.actuator.drain()
    rec1 = await h.store.get_action(r1.action.id)
    rec2 = await h.store.get_action(r2.action.id)
    assert rec1 is not None and rec1.status == "executed"
    assert rec1.post_as == "maria"
    assert rec1.external_ref.get("posted_as") == "maria"
    assert rec2 is not None and rec2.status == "executed"
    assert rec2.post_as is None
    assert "posted_as" not in rec2.external_ref
    replies = h.forge.writes_of("reply_to_review_comment")
    assert len(replies) == 2
    assert {r["comment_id"] for r in replies} == {4732244491, 4732244492}
