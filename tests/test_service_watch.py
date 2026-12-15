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

"""Proactive Feishu alerts for new code_repo PRs and deployable commits."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from auto_maintainer.domain.actions import (
    ActionKind,
    ActionStatus,
    CodePrPayload,
    make_action,
)
from auto_maintainer.domain.dispatch import MemberDispatchProfile
from auto_maintainer.domain.ports import CommitInfo
from auto_maintainer.domain.records import ActionRecord
from auto_maintainer.domain.snapshot import (
    CheckConclusion,
    CheckRun,
    CheckStatus,
    Mergeable,
)
from auto_maintainer.testing.fakes import FakeUpdater, make_pr
from auto_maintainer.testing.harness import Harness

REPO = "acme/widget"
CODE_REPO = "acme/auto-maintainer"


def _card_md(card: dict[str, Any]) -> str:
    return "\n".join(
        str(el.get("content") or "")
        for el in card.get("elements") or []
        if el.get("tag") == "markdown"
    )


def _card_actions(card: dict[str, Any]) -> list[dict[str, Any]]:
    for el in card.get("elements") or []:
        if el.get("tag") == "action":
            return list(el.get("actions") or [])
    return []


async def test_watch_code_repo_alerts_new_prs_and_deduplicates(tmp_path: Path) -> None:
    """New open PRs on code_repo trigger a single Feishu DM with a merge button."""
    h = await Harness.create(tmp_path, repo=REPO, code_repo=CODE_REPO)
    try:
        h.feishu.app_configured = True
        h.service.settings.base_url = "https://am.example.com"
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )

        pr42 = make_pr(
            repo=CODE_REPO,
            number=42,
            title="feat: add branch CI panel",
            author="dev1",
            head_ref="feat/branch-ci",
            base_ref="main",
            mergeable=Mergeable.MERGEABLE,
            checks=[
                CheckRun(
                    id=1,
                    name="pytest",
                    status=CheckStatus.COMPLETED,
                    conclusion=CheckConclusion.SUCCESS,
                )
            ],
        )
        h.forge.put_pr(pr42)

        res1 = await h.service.watch_code_repo()
        assert res1["notified_prs"] == [42]
        assert len(h.feishu.sent_user_cards) == 1
        dest, card = h.feishu.sent_user_cards[0]
        assert dest == "ou_maria"
        assert "#42" in card["header"]["title"]["content"]
        md = _card_md(card)
        assert "feat: add branch CI panel" in md
        assert CODE_REPO in md
        assert "https://am.example.com/service" in md
        btns = _card_actions(card)
        assert btns[0]["value"] == {"am_action": "code_merge", "number": 42}

        # Polling again does not duplicate the PR alert.
        res2 = await h.service.watch_code_repo()
        assert res2["notified_prs"] == []
        assert len(h.feishu.sent_user_cards) == 1

        # A second PR triggers one new alert only for #43.
        pr43 = make_pr(
            repo=CODE_REPO,
            number=43,
            title="fix: flaky check",
            author="dev2",
            head_ref="fix/flake",
            base_ref="main",
        )
        h.forge.put_pr(pr43)
        res3 = await h.service.watch_code_repo()
        assert res3["notified_prs"] == [43]
        assert len(h.feishu.sent_user_cards) == 2
        assert "#43" in h.feishu.sent_user_cards[1][1]["header"]["title"]["content"]
    finally:
        await h.close()


async def test_watch_code_repo_skips_recent_self_improve_code_pr(
    tmp_path: Path,
) -> None:
    """PRs just opened by self-improvement (code.pr) are not double-alerted by the watcher."""
    h = await Harness.create(tmp_path, repo=REPO, code_repo=CODE_REPO)
    try:
        h.feishu.app_configured = True
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        action = make_action(
            ActionKind.CODE_PR,
            CODE_REPO,
            CodePrPayload(
                branch="am/self/improve-1",
                title="feat: self-improve",
                body="auto",
                requested_by="maria",
            ),
            discriminator="si-1",
        )
        await h.store.add_action(
            ActionRecord(
                action=action,
                status=ActionStatus.EXECUTED,
                external_ref={
                    "pr": 55,
                    "url": f"https://github.com/{CODE_REPO}/pull/55",
                },
                updated_at=h.clock.now(),
            )
        )
        h.forge.put_pr(
            make_pr(
                repo=CODE_REPO,
                number=55,
                title="feat: self-improve",
                head_ref="am/self/improve-1",
            )
        )

        res = await h.service.watch_code_repo()
        assert res["notified_prs"] == []
        assert h.feishu.sent_user_cards == []
    finally:
        await h.close()


async def test_watch_code_repo_alerts_deployable_commits_and_deduplicates(
    tmp_path: Path,
) -> None:
    """New commits ahead of the running checkout trigger one Feishu DM with Deploy button."""
    h = await Harness.create(tmp_path, repo=REPO, code_repo=CODE_REPO)
    try:
        h.feishu.app_configured = True
        h.service.settings.base_url = "https://am.example.com"
        await h.store.save_member_dispatch(
            MemberDispatchProfile(repo=REPO, login="maria", feishu_open_id="ou_maria")
        )
        updater = h.service.a.updater
        assert isinstance(updater, FakeUpdater)

        # Up-to-date: no alert.
        res0 = await h.service.watch_code_repo()
        assert res0["deploy_notified_sha"] is None
        assert h.feishu.sent_user_cards == []

        # New commits land on main -> one DM with Deploy button.
        sha1 = "b" * 40
        updater.upstream = sha1
        updater.pending = [
            CommitInfo(
                sha=sha1,
                subject="feat: notify on main CI failures",
                author="maria",
            ),
            CommitInfo(
                sha="c" * 40,
                subject="fix: rerun button on cards",
                author="bob",
            ),
        ]
        res1 = await h.service.watch_code_repo()
        assert res1["deploy_notified_sha"] == sha1
        assert len(h.feishu.sent_user_cards) == 1
        dest, card = h.feishu.sent_user_cards[0]
        assert dest == "ou_maria"
        assert "(2)" in card["header"]["title"]["content"]
        md = _card_md(card)
        assert "feat: notify on main CI failures" in md
        assert "fix: rerun button on cards" in md
        assert f"https://github.com/{CODE_REPO}/compare/" in md
        btns = _card_actions(card)
        assert btns[0]["value"] == {"am_action": "service_deploy", "sha": sha1}

        # Same upstream SHA on next poll -> no duplicate DM.
        res2 = await h.service.watch_code_repo()
        assert res2["deploy_notified_sha"] is None
        assert len(h.feishu.sent_user_cards) == 1

        # Another commit lands -> alerts once for the new tip SHA.
        sha2 = "f" * 40
        updater.upstream = sha2
        updater.pending = [
            CommitInfo(sha=sha2, subject="chore: bump version", author="maria"),
            *updater.pending,
        ]
        res3 = await h.service.watch_code_repo()
        assert res3["deploy_notified_sha"] == sha2
        assert len(h.feishu.sent_user_cards) == 2
        assert _card_actions(h.feishu.sent_user_cards[1][1])[0]["value"] == {
            "am_action": "service_deploy",
            "sha": sha2,
        }

        # Once deployed (pending empty), no alert is sent.
        updater.running = sha2
        updater.pending = []
        res4 = await h.service.watch_code_repo()
        assert res4["deploy_notified_sha"] is None
        assert len(h.feishu.sent_user_cards) == 2
    finally:
        await h.close()
